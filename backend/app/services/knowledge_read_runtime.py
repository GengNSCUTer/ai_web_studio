"""知识库检索线程只持有自己创建的短数据库会话。"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session


_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="knowledge-read")


async def run_knowledge_db(bind, operation):
    def execute():
        with Session(bind, autoflush=False, expire_on_commit=False) as db:
            db.execute(text("SET LOCAL statement_timeout = '3s'"))
            try:
                value = operation(db)
                db.expunge_all()
                return value
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) == "57014":
                    raise TimeoutError("知识库数据库查询超时") from exc
                raise

    return await asyncio.get_running_loop().run_in_executor(_executor, execute)


class FrozenReadSettings:
    def __init__(self, service, user_id):
        self.config = service.get_or_create_user_settings(user_id)
        self.knowledge_keys = {kind: service.resolve_knowledge_model_api_key(user_id, kind)
                               for kind in ("embedding", "rerank")}
        self.chat_key = service.resolve_provider_api_key(user_id)

    def get_or_create_user_settings(self, user_id):
        return self.config

    def resolve_knowledge_model_api_key(self, user_id, kind):
        return self.knowledge_keys[kind]

    def resolve_provider_api_key(self, user_id):
        return self.chat_key


class KnowledgeScopeChanged(Exception):
    """已选知识片段不再属于当前账号或有效索引。"""


@dataclass(frozen=True)
class KnowledgeBinding:
    base_id: str
    document_id: str
    generation: str
    version: int | None
    content: str
    metadata_json: str | None
    chunk_index: int
    parent_id: str | None
    parent_content: str | None

    @classmethod
    def capture(cls, chunk, version, *, parent_id=None, parent_content=None):
        return cls(chunk.knowledge_base_id, chunk.document_id, chunk.index_generation, version,
                   chunk.content, chunk.metadata_json, chunk.chunk_index, parent_id, parent_content)


class KnowledgeReview:
    """证据核验覆盖全部最终知识来源。只有原本满足完整引用条件的纯知识回答可免模型审核。"""

    def __init__(self, bind, user_id, sources, bindings, *, citation_only):
        self.bind = bind
        self.user_id = user_id
        self.sources = sources
        self.citation_only = citation_only
        ids = set()
        for source in sources:
            meta = source.get("metadata") or {}
            ids.add(meta.get("chunk_id"))
            ids.update(meta.get("retained_child_ids") or ())
        ids.update({bindings[key].parent_id for key in ids if key in bindings and bindings[key].parent_id})
        self.bindings = {key: bindings.get(key) for key in ids}

    async def verify(self):
        if self.bind.dialect.name == "postgresql":
            return await run_knowledge_db(self.bind, self.check)
        with Session(self.bind) as db:
            return self.check(db)

    def check_publication(self, db, review_status):
        if not self.check(db, lock=True) and review_status == "citation_only":
            raise KnowledgeScopeChanged()

    def check(self, db, *, lock=False):
        from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
        from app.services.tools.schemas import redact_sensitive_text

        query = (select(KnowledgeChunk.id, KnowledgeChunk.knowledge_base_id, KnowledgeChunk.document_id,
                        KnowledgeChunk.index_generation, KnowledgeChunk.content, KnowledgeChunk.metadata_json,
                        KnowledgeChunk.chunk_index, KnowledgeDocument.document_version, KnowledgeBase.strict_knowledge_answer)
                 .join(KnowledgeBase, KnowledgeBase.id == KnowledgeChunk.knowledge_base_id)
                 .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
                 .where(KnowledgeChunk.id.in_(list(self.bindings)), KnowledgeChunk.user_id == self.user_id,
                        KnowledgeBase.user_id == self.user_id, KnowledgeDocument.user_id == self.user_id,
                        KnowledgeDocument.knowledge_base_id == KnowledgeBase.id, KnowledgeDocument.index_status == "indexed",
                        KnowledgeChunk.index_generation == KnowledgeBase.active_index_generation))
        rows = {row.id: row for row in db.execute(query.with_for_update(read=True) if lock else query)}
        for key, original in self.bindings.items():
            row = rows.get(key)
            if (not row or not original or type(original.version) is not int
                    or row.knowledge_base_id != original.base_id or row.document_id != original.document_id
                    or row.document_version != original.version or row.index_generation != original.generation
                    or row.content != original.content or row.chunk_index != original.chunk_index
                    or row.metadata_json != original.metadata_json):
                raise KnowledgeScopeChanged()
            stored = json.loads(row.metadata_json or "{}")
            if stored.get("document_version", original.version) != original.version:
                raise KnowledgeScopeChanged()
            if original.parent_content:
                anchor = rows.get(original.parent_id or key)
                if (not anchor or anchor.document_id != row.document_id
                        or anchor.index_generation != row.index_generation
                        or json.loads(anchor.metadata_json or "{}").get("parent_content") != original.parent_content):
                    raise KnowledgeScopeChanged()
        for source in self.sources:
            meta = source["metadata"]
            row = rows[meta["chunk_id"]]
            if (row.knowledge_base_id != meta.get("knowledge_base_id") or row.document_id != meta.get("document_id")
                    or (meta.get("document_version") is not None and row.document_version != meta["document_version"])):
                raise KnowledgeScopeChanged()
            if not self.bindings[row.id].parent_content:
                text = redact_sensitive_text(row.content.strip())
                body = source["display_text"]
                if not body or (body != text and (not meta.get("citation_body_truncated") or not text.startswith(body))):
                    raise KnowledgeScopeChanged()
        return self.citation_only and not any(row.strict_knowledge_answer for row in rows.values())
