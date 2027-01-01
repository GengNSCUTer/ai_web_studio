"""成员仅搜索已发布的本地 BM25 索引。分块须来自当前账号、本次选择且仍在活动代际。"""

from dataclasses import dataclass
import json

from sqlalchemy import select

from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.services.agent_team.access import Denied
from app.services.knowledge_context_service import KnowledgeContextResult, KnowledgeContextService
from app.services.knowledge_index_service import KnowledgeLexicalStore, RetrievalResult
from app.services.knowledge_read_runtime import KnowledgeBinding, KnowledgeReview, KnowledgeScopeChanged
from app.services.tools.schemas import redact_sensitive_text
from app.services.workspace_file_provenance import content_hash


def selected(run):
    payload = json.loads(run.request_json)["payload"]
    return tuple(KnowledgeContextService._normalize_knowledge_base_ids(
        payload.get("knowledge_base_id"), payload.get("knowledge_base_ids")))


def _chunks(run):
    return (select(KnowledgeChunk, KnowledgeDocument, KnowledgeBase)
            .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
            .join(KnowledgeBase, KnowledgeBase.id == KnowledgeChunk.knowledge_base_id)
            .where(KnowledgeBase.id.in_(selected(run)), KnowledgeBase.user_id == run.user_id,
                   KnowledgeDocument.user_id == run.user_id, KnowledgeChunk.user_id == run.user_id,
                   KnowledgeDocument.knowledge_base_id == KnowledgeBase.id,
                   KnowledgeDocument.index_status == "indexed",
                   KnowledgeChunk.index_generation == KnowledgeBase.active_index_generation))


def _locator(chunk, doc, base):
    if (content_hash(chunk.content) != chunk.content_hash
            or json.loads(chunk.metadata_json or "{}").get("document_version", doc.document_version)
            != doc.document_version):
        raise Denied()
    return dict(kind="knowledge_chunk", resource="knowledge", chunk_id=chunk.id, document_id=doc.id,
                base_id=base.id, generation=chunk.index_generation, version=doc.document_version,
                content_hash=chunk.content_hash, chunk_index=chunk.chunk_index)


def resolve(db, run, refs):
    if not refs:
        return []
    found = {chunk.id: (chunk, doc, base) for chunk, doc, base in db.execute(
        _chunks(run).where(KnowledgeChunk.id.in_([ref["chunk_id"] for ref in refs])))}
    result = []
    for ref in refs:
        row = found.get(ref["chunk_id"])
        if not row or _locator(*row) != ref:
            raise Denied()
        result.append(row)
    return result


@dataclass(frozen=True)
class LocalKnowledge:
    ids: tuple[str, ...]

    def search(self, persistence, focus):
        with persistence.sessions() as db:
            run = persistence._lock(db)
            if self.ids != selected(run):
                raise Denied()
            bases = db.execute(select(KnowledgeBase.id, KnowledgeBase.active_index_generation,
                                      KnowledgeBase.max_context_chunks)
                               .where(KnowledgeBase.id.in_(self.ids), KnowledgeBase.user_id == run.user_id)).all()
        quota = persistence.policy["max_calls_per_plan"]
        store = KnowledgeLexicalStore()
        candidates = []
        for key, generation, limit in bases:
            try:
                hits = store.search(knowledge_base_id=key, generation_id=generation, query=focus,
                                    top_k=min(quota, limit))
            except (OSError, RuntimeError):
                # 缺失或损坏的索引不得触发重建、全量读取或外部召回。
                continue
            if not hits:
                continue
            with persistence.sessions() as db:
                run = persistence._lock(db)
                matches = {chunk.vector_id: _locator(chunk, doc, base) for chunk, doc, base in db.execute(
                    _chunks(run).where(KnowledgeBase.id == key, KnowledgeChunk.index_generation == generation,
                                       KnowledgeChunk.vector_id.in_([hit.vector_id for hit in hits])))}
                candidates.extend((hit.coverage, hit.score, matches[hit.vector_id]) for hit in hits
                                  if hit.vector_id in matches)
        return [item[2] for item in sorted(candidates, key=lambda item: item[:2], reverse=True)[:quota]]

    def excerpts(self, db, run, refs):
        if self.ids != selected(run):
            raise Denied()
        return [dict(resource="knowledge", excerpt=redact_sensitive_text(chunk.content)[:base.max_context_chars])
                for chunk, _, base in resolve(db, run, refs)]

    def review(self, persistence, refs):
        with persistence.sessions() as db:
            run = persistence._lock(db)
            if self.ids != selected(run):
                raise KnowledgeScopeChanged()
            try:
                rows = resolve(db, run, refs)
            except Denied as exc:
                raise KnowledgeScopeChanged() from exc
            sources, bindings = [], {}
            for chunk, doc, base in rows:
                if chunk.id in bindings:
                    continue
                bindings[chunk.id] = KnowledgeBinding.capture(chunk, doc.document_version)
                hit = RetrievalResult(chunk, 0., {"document_version": doc.document_version,
                                                   "file_name": doc.file_name}, rank_source="lexical")
                sources.extend(KnowledgeContextService._build_sources(
                    knowledge_base_id=base.id, knowledge_base_name=base.name, results=[hit]))
            KnowledgeReview(db.get_bind(), run.user_id, [s.to_public_dict() for s in sources], bindings,
                            citation_only=False).check(db)
            return KnowledgeContextResult(None, sources=sources, bindings=bindings)
