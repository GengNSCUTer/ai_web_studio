"""知识库检索线程只持有自己创建的短数据库会话。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor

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


class KnowledgeReview:
    """复用检索的归属与有效代次。发请求前短读，发布时才在同一事务中锁定所选片段。"""

    def __init__(self, bind, user_id, sources):
        self.bind = bind
        self.user_id = user_id
        self.sources = sources

    async def verify(self):
        if self.bind.dialect.name == "postgresql":
            return await run_knowledge_db(self.bind, self.check)
        with Session(self.bind) as db:
            return self.check(db)

    def check(self, db, *, lock=False):
        from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
        from app.services.tools.schemas import redact_sensitive_text

        ids = [source["metadata"]["chunk_id"] for source in self.sources]
        query = (select(KnowledgeChunk.id, KnowledgeChunk.knowledge_base_id, KnowledgeChunk.document_id,
                        KnowledgeChunk.content, KnowledgeDocument.document_version, KnowledgeBase.strict_knowledge_answer)
                 .join(KnowledgeBase, KnowledgeBase.id == KnowledgeChunk.knowledge_base_id)
                 .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
                 .where(KnowledgeChunk.id.in_(ids), KnowledgeChunk.user_id == self.user_id,
                        KnowledgeBase.user_id == self.user_id, KnowledgeDocument.user_id == self.user_id,
                        KnowledgeDocument.knowledge_base_id == KnowledgeBase.id,
                        KnowledgeChunk.index_generation == KnowledgeBase.active_index_generation))
        rows = {row.id: row for row in db.execute(query.with_for_update(read=True) if lock else query)}
        for source in self.sources:
            meta = source["metadata"]
            row = rows.get(meta["chunk_id"])
            if (not row or row.knowledge_base_id != meta["knowledge_base_id"] or row.document_id != meta["document_id"]
                    or row.document_version != meta["document_version"]
                    or redact_sensitive_text(row.content.strip()) != source["display_text"]):
                raise KnowledgeScopeChanged()
        return not any(row.strict_knowledge_answer for row in rows.values())
