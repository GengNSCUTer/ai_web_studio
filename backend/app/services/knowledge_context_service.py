from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from itertools import zip_longest
from types import SimpleNamespace
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.repositories.knowledge_repo import (
    KnowledgeBaseRepository,
    KnowledgeChunkRepository,
    KnowledgeRetrievalLogRepository,
)
from app.repositories.setting_repo import UserSettingRepository
from app.services.knowledge_index_service import KnowledgeRerankService, RetrievalResult
from app.services.knowledge_query_rewriter import (
    KnowledgeQueryRewriteResult,
    KnowledgeQueryRewriteService,
)
from app.services.knowledge_retrieval_pipeline import KnowledgeRetrievalPipeline, QueryEmbeddings
from app.services.knowledge_error import (
    classify_knowledge_error,
    public_knowledge_error_message,
)
from app.services.setting_service import SettingService
from app.services.tools.schemas import ExternalSource
from app.services.knowledge_parent_context import unique_parent_results, bounded_evidence, parent_excerpt
from app.services.knowledge_read_runtime import FrozenReadSettings, KnowledgeBinding, run_knowledge_db
from app.services.knowledge_relevance import query_anchors
from app.services.evidence_context import EvidenceSection, build_evidence_section, complete_excerpt


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class KnowledgeContextResult:
    context_text: str | None
    sources: list[ExternalSource] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    retrieval_log_id: str | None = None
    retrieval_log_ids: list[str] = field(default_factory=list)
    evidence_section: EvidenceSection | None = None
    candidates: tuple[RetrievalResult, ...] = ()
    base: object | None = None
    bindings: dict[str, KnowledgeBinding] = field(default_factory=dict, repr=False)
    context_char_limit: int | None = None
    strict: bool = False


class KnowledgeContextService:
    """Retrieves indexed knowledge chunks and formats them for chat context."""

    def __init__(
        self,
        *,
        db: Session,
        user_id: str,
        index_service: object | None = None,
        query_rewriter: KnowledgeQueryRewriteService | None = None,
    ) -> None:
        self.db = db
        self.user_id = user_id
        self.chunk_repo = KnowledgeChunkRepository(db)
        self.index_service = index_service
        self.query_rewriter = query_rewriter or KnowledgeQueryRewriteService()
        bind = db.get_bind()
        self.pg_bind = bind if bind.dialect.name == "postgresql" else None

    async def _db_call(self, operation):
        if self.pg_bind is None:
            return operation(self.db)
        return await run_knowledge_db(self.pg_bind, operation)

    async def _load_settings(self) -> FrozenReadSettings:
        return await self._db_call(lambda db: FrozenReadSettings(SettingService(UserSettingRepository(db)), self.user_id))

    async def build_context(
        self,
        *,
        knowledge_base_id: str | None,
        knowledge_base_ids: list[str] | None = None,
        query: str,
        recent_messages: list[object] | None = None,
        rewrite_provider: dict[str, str | None] | None = None,
    ) -> KnowledgeContextResult:
        resolved_ids = self._normalize_knowledge_base_ids(knowledge_base_id, knowledge_base_ids)
        if not resolved_ids:
            return self._empty(enabled=False)
        rewrite = await self.query_rewriter.rewrite_async(
            query=query,
            recent_messages=recent_messages,
            **(rewrite_provider or {}),
        )
        if len(resolved_ids) == 1:
            return await self._build_single_context(
                knowledge_base_id=resolved_ids[0],
                original_query=rewrite.original_query,
                retrieval_query=rewrite.rewritten_query,
                rewrite=rewrite,
            )

        if not rewrite.original_query:
            return self._empty(
                enabled=True,
                knowledge_base_ids=resolved_ids,
                notices=["当前问题为空，已跳过知识库检索。"],
            )

        started_at = time.monotonic()
        # 测试替身仍可通过原来的单库结果接口供给上下文。
        collect_only = self.index_service is None
        embeddings = QueryEmbeddings()
        settings_lock = asyncio.Lock()
        snapshot = None

        async def retrieval_settings() -> FrozenReadSettings:
            # 仅在首个可检索库通过预检后加载，失败时其他库可重试。
            nonlocal snapshot
            async with settings_lock:
                if snapshot is None:
                    snapshot = await self._load_settings()
                return snapshot

        tasks = [asyncio.create_task(self._build_single_context(
            knowledge_base_id=base_id,
            original_query=rewrite.original_query,
            retrieval_query=rewrite.rewritten_query,
            rewrite=rewrite, collect_only=collect_only, embeddings=embeddings,
            load_settings=retrieval_settings,
        )) for base_id in resolved_ids]
        try:
            partials = await asyncio.gather(*tasks)
        except BaseException:
            # 父运行的额度、授权或租约失效时，先回收其余库的检索再退出。
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            await embeddings.close()
        latency_ms = int((time.monotonic() - started_at) * 1000)
        notices = [notice for partial in partials for notice in partial.notices]
        if collect_only:
            ranked_sources, rank_mode = await self._rank_multi(partials, rewrite.rewritten_query,
                timeout=max(0., settings.knowledge_context_timeout_seconds - (time.monotonic() - started_at)))
        else:
            ranked_sources = [source for partial in partials for source in partial.sources]
            rank_mode = "injected_candidates"
        budgets = [part.base.max_context_chars for part in partials if part.base is not None]
        max_context_chars = min(sum(budgets), 30000) if budgets else 12000
        injected_sources = self._relabel_sources(ranked_sources)
        evidence_section = self._evidence_section(injected_sources, query=rewrite.original_query).fit(
            lambda value: len(value.render()) <= max_context_chars)
        known_labels = [source.citation_label for source in injected_sources]
        injected_sources = [ExternalSource(**unit.public_source()) for unit in evidence_section.units]
        context_text = evidence_section.render() if evidence_section.units else None
        retrieval_log_ids = [partial.retrieval_log_id for partial in partials if partial.retrieval_log_id]
        diagnostics = self._merge_multi_diagnostics(
            partials=partials,
            knowledge_base_ids=resolved_ids,
            latency_ms=latency_ms,
            context_text=context_text,
            injected_count=len(evidence_section.units),
            retrieval_log_ids=retrieval_log_ids,
            rewrite=rewrite,
        )
        if collect_only:
            await self._save_global_selection(partials, injected_sources, rank_mode)
        diagnostics["knowledge_global_ranking"] = rank_mode
        diagnostics["knowledge_rerank_used"] = int(rank_mode == "global_rerank" or diagnostics["knowledge_rerank_used"])
        diagnostics["knowledge_retrieval_latency_ms"] = int((time.monotonic() - started_at) * 1000)
        return KnowledgeContextResult(
            context_text=context_text, strict=any(part.strict for part in partials),
            sources=injected_sources,
            notices=notices,
            diagnostics=diagnostics,
            details={
                "knowledge_sources": [source.to_public_dict() for source in injected_sources],
                "knowledge_retrieval_log_ids": retrieval_log_ids,
                "knowledge_base_ids": resolved_ids,
                "knowledge_query_rewrite": rewrite.to_public_dict(),
                "knowledge_known_source_labels": known_labels,
            },
            retrieval_log_id=retrieval_log_ids[0] if retrieval_log_ids else None,
            retrieval_log_ids=retrieval_log_ids,
            bindings={key: value for part in partials for key, value in part.bindings.items()},
            context_char_limit=max_context_chars,
            evidence_section=evidence_section,
        )

    async def _save_global_selection(self, partials, sources, rank_mode):
        def save(db):
            repo = KnowledgeRetrievalLogRepository(db)
            for part in partials:
                if not part.retrieval_log_id:
                    continue
                log = repo.get_by_user(part.retrieval_log_id, self.user_id)
                if not log:
                    continue
                selected = [source.to_public_dict() for source in sources
                            if source.metadata["retrieval_log_id"] == log.id]
                log.selected_json = json.dumps([{**source["metadata"], "preview": source["display_text"][:1200],
                    "score": source["score"], "rank": source["rank"]} for source in selected], ensure_ascii=False)
                diagnostics = json.loads(log.diagnostics_json or "{}")
                diagnostics.update(knowledge_global_ranking=rank_mode, knowledge_chunks_injected=len(selected))
                log.diagnostics_json = json.dumps(diagnostics, ensure_ascii=False)
            db.commit()
        await self._db_call(save)

    @staticmethod
    def _multi_pool(partials):
        """按库轮流取同一名次，避免某一库占满统一精排池。"""
        groups = [tuple((part, result) for result in part.candidates) for part in partials]
        return [entry for row in zip_longest(*groups) for entry in row if entry is not None][:100]

    @staticmethod
    def _rerank_excerpt(content: str, anchors: tuple[str, ...], limit: int) -> str:
        if len(content) <= limit:
            return content
        # 以查询命中最多的窗口为准，超长的候选不固定读取开头。
        normalized = content.lower()
        offsets = [0, len(content) - limit]
        for anchor in anchors:
            for offset in (normalized.find(anchor), normalized.rfind(anchor)):
                if offset >= 0:
                    offsets.append(min(max(0, offset - limit // 3), len(content) - limit))
        best = max(offsets, key=lambda start: (sum(anchor in normalized[start:start + limit] for anchor in anchors), -start))
        return content[best:best + limit]

    async def _rank_multi(self, partials, query, *, timeout):
        from app.services.branch_service import BranchBudgetExceeded
        from app.services.chat_tool_runtime import ChatToolStateUnavailable

        pool = self._multi_pool(partials)
        rank_mode = "local_rank_interleave"
        if len(pool) > 1 and timeout > 0 and all(part.base.rerank_enabled for part, _ in pool):
            try:
                config = await self._load_settings()
                model = SimpleNamespace(rerank_provider=config.config.knowledge_rerank_provider,
                                        rerank_model=config.config.knowledge_rerank_model)
                if config.knowledge_keys["rerank"] and model.rerank_provider != "ollama":
                    anchors = query_anchors(query)
                    limit = max(1, settings.knowledge_rerank_document_chars)
                    reranked = await asyncio.wait_for(KnowledgeRerankService(config).rerank(user_id=self.user_id,
                        knowledge_base=model, query=query,
                        documents=[self._rerank_excerpt(result.chunk.content, anchors, limit) for _, result in pool],
                        top_n=len(pool)), timeout=timeout)
                    ranked = {}
                    for index, score in reranked:
                        if 0 <= index < len(pool) and math.isfinite(score):
                            ranked.setdefault(index, score)
                    if ranked:
                        reranked_pool = [(pool[i][0], replace(pool[i][1], rerank_score=score, rank_source="global_rerank"))
                                         for i, score in sorted(ranked.items(), key=lambda item: -item[1])]
                        pool = [*reranked_pool, *(entry for i, entry in enumerate(pool) if i not in ranked)]
                        rank_mode = "global_rerank"
            except (BranchBudgetExceeded, ChatToolStateUnavailable):
                raise
            except Exception as exc:
                logger.info("knowledge global ranking fallback error_code=%s", classify_knowledge_error(exc))
        owners = {part.base.id: part for part, _ in pool}
        counts: dict[str, int] = {}
        selected = []
        for result in unique_parent_results([result for _, result in pool]):
            key = result.chunk.knowledge_base_id
            part = owners[key]
            if counts.get(key, 0) >= part.base.max_context_chunks:
                continue
            counts[key] = counts.get(key, 0) + 1
            selected.extend(self._build_sources(knowledge_base_id=key, knowledge_base_name=part.base.name,
                results=[result], retrieval_log_id=part.retrieval_log_id, limit=part.base.max_context_chars, query=query))
        return selected, rank_mode

    async def _build_single_context(
        self,
        *,
        knowledge_base_id: str,
        original_query: str,
        retrieval_query: str,
        rewrite: KnowledgeQueryRewriteResult,
        collect_only: bool = False,
        embeddings: QueryEmbeddings | None = None,
        load_settings: Callable[[], Awaitable[FrozenReadSettings]] | None = None,
    ) -> KnowledgeContextResult:
        def preflight(db):
            base = KnowledgeBaseRepository(db).get_by_user(knowledge_base_id, self.user_id)
            count = KnowledgeChunkRepository(db).count_by_knowledge_base(
                base.id, self.user_id, index_generation=base.active_index_generation or "legacy"
            ) if base and original_query else 0
            return base, count

        try:
            knowledge_base, total_chunks = await self._db_call(preflight)
        except TimeoutError:
            return self._empty(enabled=True, error=1, knowledge_base_id=knowledge_base_id,
                notices=["所选知识库的归属或索引数量查询超时，已跳过该库，本轮资料可能不完整。"])
        if not knowledge_base:
            return self._empty(
                enabled=True,
                error=1,
                notices=["所选知识库不存在或无权访问，已跳过知识库检索。"],
            )

        if not original_query:
            return self._empty(
                enabled=True,
                knowledge_base_id=knowledge_base.id,
                knowledge_base_name=knowledge_base.name, strict=knowledge_base.strict_knowledge_answer,
                notices=["当前问题为空，已跳过知识库检索。"],
            )

        if total_chunks <= 0:
            return self._empty(
                enabled=True,
                knowledge_base_id=knowledge_base.id,
                knowledge_base_name=knowledge_base.name, strict=knowledge_base.strict_knowledge_answer,
                notices=[f"知识库「{knowledge_base.name}」尚未生成索引，已跳过检索。"],
            )

        from app.services.branch_service import BranchBudgetExceeded
        from app.services.chat_tool_runtime import ChatToolStateUnavailable
        started_at = time.monotonic()
        try:
            index_service = self.index_service
            if index_service is None:
                frozen = await (load_settings or self._load_settings)()
                index_service = KnowledgeRetrievalPipeline(chunk_repo=self.chunk_repo, setting_service=frozen,
                                                            query_embeddings=embeddings)
            options = {}
            if isinstance(index_service, KnowledgeRetrievalPipeline):
                options = {"skip_rerank": collect_only,
                    "evidence_limit": min(knowledge_base.max_context_chunks, knowledge_base.rerank_top_n)
                    if knowledge_base.rerank_enabled and knowledge_base.rerank_top_n else knowledge_base.max_context_chunks}
            results = await asyncio.wait_for(
                index_service.retrieve_async(
                    user_id=self.user_id,
                    knowledge_base=knowledge_base,
                    query=retrieval_query,
                    top_k=min(50, max(knowledge_base.retrieval_top_k, 2 * knowledge_base.max_context_chunks))
                        if collect_only else knowledge_base.retrieval_top_k,
                    **options,
                ),
                timeout=settings.knowledge_context_timeout_seconds,
            )
            bindings = await self._bindings(results, knowledge_base.id)
        except (BranchBudgetExceeded, ChatToolStateUnavailable):
            raise
        except asyncio.TimeoutError:
            return self._empty(
                enabled=True,
                error=1,
                knowledge_base_id=knowledge_base.id,
                knowledge_base_name=knowledge_base.name, strict=knowledge_base.strict_knowledge_answer,
                notices=[
                    f"知识库「{knowledge_base.name}」检索超过 {settings.knowledge_context_timeout_seconds} 秒，已跳过本轮知识库上下文。"
                ],
                latency_ms=int((time.monotonic() - started_at) * 1000),
            )
        except Exception as exc:
            error_code = classify_knowledge_error(exc)
            # 异常文本可能带有远端 URL、查询参数或凭据，日志只记录稳定错误码和类型。
            logger.warning(
                "knowledge context retrieval failed: knowledge_base_id=%s error_code=%s exception_type=%s",
                knowledge_base.id,
                error_code,
                type(exc).__name__,
            )
            return self._empty(
                enabled=True,
                error=1,
                knowledge_base_id=knowledge_base.id,
                knowledge_base_name=knowledge_base.name, strict=knowledge_base.strict_knowledge_answer,
                notices=[
                    public_knowledge_error_message(
                        error_code,
                        knowledge_base_name=knowledge_base.name,
                    )
                ],
                latency_ms=int((time.monotonic() - started_at) * 1000),
            )
        latency_ms = int((time.monotonic() - started_at) * 1000)

        context_char_limit = knowledge_base.max_context_chars
        unique_results = unique_parent_results(results) if not collect_only else results
        target = max(1, min(knowledge_base.max_context_chunks, knowledge_base.retrieval_top_k))
        if knowledge_base.rerank_enabled and knowledge_base.rerank_top_n and self.index_service is None:
            target = min(target, knowledge_base.rerank_top_n)
        injected_results = [] if collect_only else unique_results[:target]
        base_diagnostics = {
            "knowledge_retrieval_enabled": 1,
            "knowledge_base_id": knowledge_base.id,
            "knowledge_base_name": knowledge_base.name,
            "knowledge_chunks_total": total_chunks,
            "knowledge_chunks_retrieved": len(results),
            "knowledge_parent_duplicates_removed": len(results) - len(unique_results),
            "knowledge_parent_expansions_truncated": sum(bool(item.metadata.get("parent_expansion_truncated")) for item in injected_results),
            "knowledge_chunks_injected": len(injected_results),
            "knowledge_context_chars": 0,
            "knowledge_rerank_enabled": int(bool(knowledge_base.rerank_enabled)),
            "knowledge_rerank_used": int(any(result.rerank_score is not None for result in injected_results)),
            "knowledge_retrieval_latency_ms": latency_ms,
            "knowledge_query_rewrite_used": int(rewrite.did_rewrite),
            "knowledge_query_rewrite_strategy": rewrite.strategy,
            **{f"knowledge_{key}": value for key, value in getattr(index_service, "diagnostics", {}).items()},
        }
        log_diagnostics = {
            **base_diagnostics,
            "knowledge_original_query": original_query,
            "knowledge_retrieval_query": retrieval_query,
            "knowledge_query_rewrite_reason": rewrite.reason,
            "knowledge_query_rewrite_context_message_id": rewrite.context_message_id,
        }
        def create_log(db):
            return KnowledgeRetrievalLogRepository(db).create(
                user_id=self.user_id, knowledge_base_id=knowledge_base.id, query=original_query,
                retrieval_mode=knowledge_base.retrieval_mode, top_k=knowledge_base.retrieval_top_k,
                rerank_enabled=bool(knowledge_base.rerank_enabled),
                rerank_model=knowledge_base.rerank_model if knowledge_base.rerank_enabled else None,
                candidates=self._serialize_results(results), selected=[], diagnostics=log_diagnostics,
                sources=[], status="success", elapsed_ms=latency_ms)

        retrieval_log = await self._db_call(create_log)
        if collect_only:
            return KnowledgeContextResult(None, diagnostics=base_diagnostics, retrieval_log_id=retrieval_log.id,
                candidates=tuple(results), base=knowledge_base, bindings=bindings, strict=knowledge_base.strict_knowledge_answer)
        sources = self._build_sources(
            knowledge_base_id=knowledge_base.id,
            knowledge_base_name=knowledge_base.name,
            results=injected_results,
            retrieval_log_id=retrieval_log.id,
            limit=knowledge_base.max_context_chars,
            query=original_query,
        )
        evidence_section = self._evidence_section(sources, query=original_query).fit(
            lambda value: len(value.render()) <= knowledge_base.max_context_chars)
        known_labels = [source.citation_label for source in sources]
        sources = [ExternalSource(**unit.public_source()) for unit in evidence_section.units]
        visible = {source.metadata["chunk_id"]: source for source in sources}
        selected_results = [replace(item, metadata={**item.metadata,
            "context_content": visible[item.chunk.id].display_text}) for item in injected_results if item.chunk.id in visible]
        retrieval_log.selected_json = json.dumps(self._serialize_results(selected_results), ensure_ascii=False)
        base_diagnostics.update({"knowledge_chunks_selected": len(selected_results),
                                 "knowledge_chunks_injected": len(evidence_section.units),
                                 "knowledge_context_chars": len(evidence_section.render()) if evidence_section.units else 0})
        retrieval_log.diagnostics_json = json.dumps({**log_diagnostics, **base_diagnostics}, ensure_ascii=False)
        await self._db_call(lambda db: KnowledgeRetrievalLogRepository(db).save(retrieval_log))
        return KnowledgeContextResult(
            context_text=evidence_section.render() if evidence_section.units else None,
            sources=sources,
            notices=[],
            diagnostics={**base_diagnostics, "knowledge_retrieval_log_id": retrieval_log.id},
            details={
                "knowledge_sources": [source.to_public_dict() for source in sources],
                "knowledge_retrieval_log_id": retrieval_log.id,
                "knowledge_retrieval_log_ids": [retrieval_log.id],
                "knowledge_query_rewrite": rewrite.to_public_dict(),
                "knowledge_known_source_labels": known_labels,
            },
            retrieval_log_id=retrieval_log.id,
            retrieval_log_ids=[retrieval_log.id],
            bindings=bindings, base=knowledge_base, context_char_limit=context_char_limit,
            strict=knowledge_base.strict_knowledge_answer,
            evidence_section=evidence_section,
        )

    async def _bindings(self, results, base_id):
        """仅在本轮保留完整原文。旧索引缺少版本时按归属补读，不给旧来源补发免审资格。"""
        from sqlalchemy import select
        from app.models.knowledge import KnowledgeDocument

        missing = {r.chunk.document_id for r in results if r.metadata.get("document_version") is None
                   and r.chunk.retrieved_document_version is None}
        versions = {}
        if missing:
            query = select(KnowledgeDocument.id, KnowledgeDocument.document_version).where(
                KnowledgeDocument.id.in_(missing), KnowledgeDocument.knowledge_base_id == base_id,
                KnowledgeDocument.user_id == self.user_id)
            versions = await self._db_call(lambda db: dict(db.execute(query).all()))
        bindings = {}
        for result in results:
            chunk = result.chunk
            version = result.metadata.get("document_version")
            if version is None:
                version = chunk.retrieved_document_version or versions.get(chunk.document_id)
            anchor = result.parent_anchor
            if anchor is not None:
                bindings.setdefault(anchor.id, KnowledgeBinding.capture(anchor, version))
            bindings[chunk.id] = KnowledgeBinding.capture(chunk, version,
                parent_id=anchor.id if anchor else None, parent_content=result.metadata.get("parent_content"))
        return bindings

    @staticmethod
    def _empty(
        *,
        enabled: bool,
        strict: bool = False,
        error: int = 0,
        knowledge_base_id: str | None = None,
        knowledge_base_ids: list[str] | None = None,
        knowledge_base_name: str | None = None,
        notices: list[str] | None = None,
        latency_ms: int = 0,
    ) -> KnowledgeContextResult:
        resolved_ids = knowledge_base_ids or ([knowledge_base_id] if knowledge_base_id else [])
        return KnowledgeContextResult(
            context_text=None, strict=strict,
            sources=[],
            notices=notices or [],
            diagnostics={
                "knowledge_retrieval_enabled": int(enabled),
                "knowledge_base_id": knowledge_base_id or "",
                "knowledge_base_ids": ",".join(resolved_ids),
                "knowledge_base_count": len(resolved_ids),
                "knowledge_base_name": knowledge_base_name or "",
                "knowledge_chunks_total": 0,
                "knowledge_chunks_retrieved": 0,
                "knowledge_chunks_injected": 0,
                "knowledge_context_chars": 0,
                "knowledge_rerank_enabled": 0,
                "knowledge_rerank_used": 0,
                "knowledge_retrieval_error": error,
                "knowledge_retrieval_latency_ms": latency_ms,
            },
            details={"knowledge_sources": []},
        )

    @staticmethod
    def _normalize_knowledge_base_ids(
        knowledge_base_id: str | None,
        knowledge_base_ids: list[str] | None,
    ) -> list[str]:
        values = [item.strip() for item in (knowledge_base_ids or []) if item and item.strip()]
        if knowledge_base_id and knowledge_base_id.strip():
            values.insert(0, knowledge_base_id.strip())
        return list(dict.fromkeys(values))[:10]

    @staticmethod
    def _evidence_section(sources: list[ExternalSource], *, query: str = "") -> EvidenceSection:
        multi = len({source.metadata.get("knowledge_base_id") for source in sources}) > 1
        return build_evidence_section("knowledge_context", sources,
            intro=("多知识库检索。" if multi else "") + "核对对象、关系和时间后引[KBn]，短答取最短完整原文，不足时说明。",
            anchors=query_anchors(query) if settings.knowledge_evidence_coverage_enabled else ())

    @staticmethod
    def _context_header(index: int, result: RetrievalResult) -> str:
        file_name = str(result.metadata.get("file_name") or "unknown")
        score = result.rerank_score if result.rerank_score is not None else result.score
        expansion = "；parent-child：已扩展" if KnowledgeContextService._is_parent_child_result(result) else ""
        return f"\n[KB{index}] 文件：{file_name}；chunk：{result.chunk.chunk_index}；score：{score:.4f}{expansion}"

    @staticmethod
    def _prepare_context_results(*, knowledge_base_name: str, results: list[RetrievalResult], max_chars: int) -> list[RetrievalResult]:
        """先去重再按候选数分配预算，避免大父块吃掉其他证据的全部空间。"""
        results = unique_parent_results(results)
        prefix = f"知识库：{knowledge_base_name}\n请优先依据以下知识库片段回答；若片段不足以回答，请明确说明不确定。"
        remaining = max_chars - len(prefix)
        selected = []
        expand_parents = any(KnowledgeContextService._is_parent_child_result(item) for item in results)
        for index, result in enumerate(results, 1):
            header = KnowledgeContextService._context_header(index, result)
            capacity = (remaining // (len(results) - index + 1) if expand_parents else remaining) - len(header) - 2
            if capacity <= 120:
                # 极小窗口至少允许最佳证据，仍不突破总预算。
                capacity = remaining - len(header) - 2
            if capacity <= 120:
                break
            existing = result.metadata.get("context_content")
            content = existing[:capacity] if isinstance(existing, str) else bounded_evidence(result, capacity)
            content = content.strip()
            original = (result.metadata.get("parent_content") if KnowledgeContextService._is_parent_child_result(result)
                        else result.chunk.content).strip()
            if len(content) < len(original) and (not isinstance(existing, str) or len(existing) > capacity):
                safe = complete_excerpt(content, len(content) - 1)
                child = result.chunk.content.strip()
                # 父块取窗无法保留完整命中区时，退回完整Child，而不是保留半个句子/代码。
                if child in content and child not in safe and len(child) <= capacity:
                    safe = child
                content = safe
            if not content:
                continue
            selected.append(replace(result, metadata={**result.metadata, "context_content": content,
                "evidence_original_body_chars": len(original), "evidence_body_start": max(0, original.find(content)),
                "evidence_pretruncated": len(content) < len(original),
                "parent_expansion_truncated": bool(KnowledgeContextService._is_parent_child_result(result)
                    and len(content) < len(result.metadata["parent_content"]))}))
            remaining -= len(header) + 2 + len(content)
        return selected

    @staticmethod
    def _format_context(*, knowledge_base_name: str, results: list[RetrievalResult], max_chars: int) -> str | None:
        results = KnowledgeContextService._prepare_context_results(
            knowledge_base_name=knowledge_base_name, results=results, max_chars=max_chars)
        if not results:
            return None
        lines = [f"知识库：{knowledge_base_name}", "请优先依据以下知识库片段回答；若片段不足以回答，请明确说明不确定。"]
        used_chars = sum(len(line) for line in lines)
        for index, result in enumerate(results, start=1):
            header = KnowledgeContextService._context_header(index, result)
            content = KnowledgeContextService._result_display_text(result).strip()
            remaining = max_chars - used_chars - len(header)
            if remaining <= 120:
                break
            if len(content) > remaining:
                content = content[:remaining].rstrip() + "..."
            lines.append(f"{header}\n{content}")
            used_chars += len(header) + len(content)
        return "\n".join(lines).strip() if len(lines) > 2 else None

    @staticmethod
    def _prepare_multi_sources(results: list[ExternalSource], max_chars: int) -> list[ExternalSource]:
        """跨库合并仍限制父块预算，来源正文与实际注入保持一致。"""
        remaining = max_chars - len("知识库：多知识库检索\n请优先依据以下知识库片段回答；若片段不足以回答，请明确说明不确定。")
        selected = []
        has_parents = any(item.metadata.get("chunk_mode") == "parent_child" for item in results)
        for index, source in enumerate(results, 1):
            meta = source.metadata
            header = f"\n[KB{index}] 知识库：{meta.get('knowledge_base_name') or 'unknown'}；文件：{meta.get('file_name') or 'unknown'}；chunk：{meta.get('chunk_index', '')}；score：{float(source.score or 0):.4f}"
            capacity = (remaining // (len(results) - index + 1) if has_parents else remaining) - len(header) - 2
            if capacity <= 120:
                capacity = remaining - len(header) - 2
            if capacity <= 120:
                break
            text = source.display_text.strip()
            anchor = max(0, int(meta.get("context_child_offset", 0)))
            start = min(max(0, anchor - capacity // 3), max(0, len(text) - capacity))
            raw_content = text[start:start + capacity]
            content = raw_content.strip()
            if len(content) < len(text):
                content = complete_excerpt(content, len(content) - 1)
            if not content:
                continue
            selected.append(replace(source, display_text=content, metadata={**meta,
                "evidence_pretruncated": bool(meta.get("evidence_pretruncated") or len(content) < len(text)),
                "evidence_original_body_chars": max(len(text), int(meta.get("evidence_original_body_chars") or 0)),
                "evidence_body_start": int(meta.get("evidence_body_start") or 0) + start
                                       + len(raw_content) - len(raw_content.lstrip()),
                "context_child_offset": max(0, anchor - start - (len(raw_content) - len(raw_content.lstrip()))),
                "parent_expansion_truncated": bool(meta.get("parent_expansion_truncated") or (has_parents and len(content) < len(text)))}))
            remaining -= len(header) + 2 + len(content)
        return selected

    @staticmethod
    def _format_multi_context(*, results: list[ExternalSource], max_chars: int) -> str | None:
        results = KnowledgeContextService._prepare_multi_sources(results, max_chars)
        if not results:
            return None
        lines = ["知识库：多知识库检索", "请优先依据以下知识库片段回答；若片段不足以回答，请明确说明不确定。"]
        used_chars = sum(len(line) for line in lines)
        for index, source in enumerate(results, start=1):
            metadata = source.metadata or {}
            knowledge_base_name = str(metadata.get("knowledge_base_name") or "unknown")
            file_name = str(metadata.get("file_name") or "unknown")
            chunk_index = str(metadata.get("chunk_index") or "")
            score = float(source.score or 0)
            header = f"\n[KB{index}] 知识库：{knowledge_base_name}；文件：{file_name}；chunk：{chunk_index}；score：{score:.4f}"
            content = source.display_text.strip()
            remaining = max_chars - used_chars - len(header)
            if remaining <= 120:
                break
            if len(content) > remaining:
                content = content[:remaining].rstrip() + "..."
            lines.append(f"{header}\n{content}")
            used_chars += len(header) + len(content)
        return "\n".join(lines).strip() if len(lines) > 2 else None

    @staticmethod
    def _merge_multi_diagnostics(
        *,
        partials: list[KnowledgeContextResult],
        knowledge_base_ids: list[str],
        latency_ms: int,
        context_text: str | None,
        injected_count: int,
        retrieval_log_ids: list[str],
        rewrite: KnowledgeQueryRewriteResult,
    ) -> dict[str, Any]:
        total_chunks = sum(int(partial.diagnostics.get("knowledge_chunks_total", 0) or 0) for partial in partials)
        retrieved = sum(int(partial.diagnostics.get("knowledge_chunks_retrieved", 0) or 0) for partial in partials)
        errors = sum(int(partial.diagnostics.get("knowledge_retrieval_error", 0) or 0) for partial in partials)
        rerank_enabled = int(any(int(partial.diagnostics.get("knowledge_rerank_enabled", 0) or 0) for partial in partials))
        rerank_used = int(any(int(partial.diagnostics.get("knowledge_rerank_used", 0) or 0) for partial in partials))
        names = [
            str(partial.diagnostics.get("knowledge_base_name") or "")
            for partial in partials
            if str(partial.diagnostics.get("knowledge_base_name") or "").strip()
        ]
        return {
            "knowledge_retrieval_enabled": 1,
            "knowledge_base_id": knowledge_base_ids[0] if knowledge_base_ids else "",
            "knowledge_base_ids": ",".join(knowledge_base_ids),
            "knowledge_base_count": len(knowledge_base_ids),
            "knowledge_base_name": "、".join(names) if names else "多知识库",
            "knowledge_chunks_total": total_chunks,
            "knowledge_chunks_retrieved": retrieved,
            "knowledge_parent_duplicates_removed": sum(int(partial.diagnostics.get("knowledge_parent_duplicates_removed", 0)) for partial in partials),
            "knowledge_chunks_injected": injected_count,
            "knowledge_context_chars": len(context_text or ""),
            "knowledge_rerank_enabled": rerank_enabled,
            "knowledge_rerank_used": rerank_used,
            "knowledge_retrieval_error": int(errors > 0),
            "knowledge_retrieval_latency_ms": latency_ms,
            "knowledge_retrieval_log_id": retrieval_log_ids[0] if retrieval_log_ids else "",
            "knowledge_retrieval_log_ids": ",".join(retrieval_log_ids),
            "knowledge_query_rewrite_used": int(rewrite.did_rewrite),
            "knowledge_query_rewrite_strategy": rewrite.strategy,
        }

    @staticmethod
    def _relabel_sources(sources: list[ExternalSource]) -> list[ExternalSource]:
        relabeled: list[ExternalSource] = []
        for index, source in enumerate(sources, start=1):
            metadata = {**(source.metadata or {}), "citation_label": f"[KB{index}]"}
            relabeled.append(
                ExternalSource(
                    source_type=source.source_type,
                    provider=source.provider,
                    title=source.title,
                    url=source.url,
                    display_text=source.display_text,
                    rank=index,
                    score=source.score,
                    used_in_prompt=source.used_in_prompt,
                    citation_label=f"[KB{index}]",
                    metadata=json.loads(json.dumps(metadata, ensure_ascii=False, default=str)),
                )
            )
        return relabeled

    @staticmethod
    def _serialize_results(results: list[RetrievalResult]) -> list[dict[str, Any]]:
        serialized: list[dict[str, Any]] = []
        for rank, result in enumerate(results, start=1):
            serialized.append(
                {
                    "rank": rank,
                    "chunk_id": result.chunk.id,
                    "knowledge_base_id": result.chunk.knowledge_base_id,
                    "document_id": result.chunk.document_id,
                    "file_name": result.metadata.get("file_name") or "unknown",
                    "chunk_index": result.chunk.chunk_index,
                    "vector_id": result.chunk.vector_id,
                    "score": result.rerank_score if result.rerank_score is not None else result.score,
                    "vector_score": result.metadata.get("vector_score")
                    if isinstance(result.metadata.get("vector_score"), (int, float))
                    else result.score if result.rank_source in {"vector", "vector_fallback"} else None,
                    "rerank_score": result.rerank_score,
                    "rank_source": result.rank_source,
                    "char_count": result.chunk.char_count,
                    "token_estimate": result.chunk.token_estimate,
                    "source_start": result.chunk.source_start,
                    "source_end": result.chunk.source_end,
                    "preview": KnowledgeContextService._result_display_text(result)[:1200],
                    "metadata": {k: v for k, v in result.metadata.items() if k not in {"parent_content", "context_content", "matched_children"}},
                }
            )
        return serialized

    @staticmethod
    def _build_sources(
        *,
        knowledge_base_id: str,
        knowledge_base_name: str,
        results: list[RetrievalResult],
        retrieval_log_id: str | None = None,
        limit: int | None = None,
        query: str = "",
    ) -> list[ExternalSource]:
        sources: list[ExternalSource] = []
        for index, result in enumerate(results, start=1):
            file_name = str(result.metadata.get("file_name") or "unknown")
            score = result.rerank_score if result.rerank_score is not None else result.score
            metadata = {
                **{k: v for k, v in result.metadata.items() if k not in {"parent_content", "context_content", "matched_children"}},
                "knowledge_base_id": knowledge_base_id,
                "knowledge_base_name": knowledge_base_name,
                "document_id": result.chunk.document_id,
                "chunk_id": result.chunk.id,
                "chunk_index": result.chunk.chunk_index,
                "vector_score": result.metadata.get("vector_score")
                if isinstance(result.metadata.get("vector_score"), (int, float))
                else result.score if result.rank_source in {"vector", "vector_fallback"} else None,
                "rerank_score": result.rerank_score,
                "rank_source": result.rank_source,
                "source_start": result.chunk.source_start,
                "source_end": result.chunk.source_end,
                "retrieval_log_id": retrieval_log_id,
                "tool": "knowledge_retrieval",
            }
            existing = result.metadata.get("context_content")
            if limit is None and isinstance(existing, str):
                display_text = existing
            else:
                display_text, excerpt_metadata = parent_excerpt(result, limit, anchors=query_anchors(query) if settings.knowledge_evidence_coverage_enabled else ())
                metadata.update(excerpt_metadata)
            metadata["context_child_offset"] = max(0, display_text.find(result.chunk.content.strip()))
            sources.append(
                ExternalSource(
                    source_type="knowledge",
                    provider="knowledge_base",
                    title=f"{knowledge_base_name} / {file_name}",
                    display_text=display_text,
                    rank=index,
                    score=score,
                    used_in_prompt=True,
                    citation_label=f"[KB{index}]",
                    metadata=json.loads(json.dumps(metadata, ensure_ascii=False, default=str)),
                )
            )
        return sources

    @staticmethod
    def _is_parent_child_result(result: RetrievalResult) -> bool:
        return str(result.metadata.get("chunk_mode") or "") == "parent_child" and isinstance(
            result.metadata.get("parent_content"), str
        )

    @staticmethod
    def _result_display_text(result: RetrievalResult) -> str:
        content = result.metadata.get("context_content")
        if isinstance(content, str):
            return content
        parent_content = result.metadata.get("parent_content")
        if isinstance(parent_content, str) and parent_content.strip():
            return parent_content
        return result.chunk.content
