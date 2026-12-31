from datetime import datetime, timezone

from sqlalchemy import delete, select, update

from app.services.schedule_service import attach_schedule_ids, protect_schedule, require_interactive

from app.models.conversation import Conversation
from app.models.user import User
from app.models.user_memory import MemoryExtractionJob
from app.repositories.conversation_repo import ConversationRepository
from app.repositories.knowledge_repo import KnowledgeRetrievalLogRepository
from app.repositories.project_repo import ProjectRepository
from app.schemas.conversation import (
    ConversationCreate,
    ConversationListItem,
    ConversationResponse,
    ConversationUpdate,
    QuestionCursor, QuestionHit, QuestionPage, QuestionSearch,
)


class ConversationService:
    """会话业务层。

    Service 负责表达“用户可以对自己的会话做什么”：列出、读取、创建、更新、删除。
    project 归属校验属于会话业务不变量，创建/移动会话时统一在 service 内收口。
    """

    def __init__(self, repo: ConversationRepository, project_repo: ProjectRepository | None = None):
        self.repo = repo
        self.project_repo = project_repo

    def _project_belongs_to_user(self, project_id: str | None, user_id: str) -> bool:
        if project_id is None:
            return True
        if not self.project_repo:
            return False
        return self.project_repo.get_by_user(project_id, user_id) is not None

    def search_questions(self, user_id: str, payload: QuestionSearch, *,
                         exclude_conversation=None, accept=None) -> QuestionPage | None:
        if not self._project_belongs_to_user(payload.project_id, user_id):
            return None
        # 一页最多检查 200 条，命中 10 条就提前返回。游标指向最后检查的行，稀疏结果也能继续。
        window = 200
        rows = self.repo.question_window(user_id, payload.project_id, payload.cursor, window + 1,
                                         exclude_conversation=exclude_conversation)
        hits = []
        cursor = None
        try:
            for index, row in enumerate(rows):
                if index == window or len(hits) == 10:
                    return QuestionPage(items=hits, next_cursor=cursor)
                cursor = QuestionCursor(created_at=row.created_at, message_id=row.id)
                offset = row.content.find(payload.keyword)
                if offset < 0 or (accept and not accept(row)):
                    continue
                start = max(offset - 40, 0)
                end = offset + len(payload.keyword) + 40
                excerpt = ("…" if start else "") + row.content[start:end] + ("…" if end < len(row.content) else "")
                hits.append(QuestionHit(conversation_id=row.conversation_id, message_id=row.id,
                                        created_at=row.created_at, excerpt=excerpt))
        finally:
            rows.close()
        return QuestionPage(items=hits, next_cursor=None)

    def list_conversations(
        self,
        user_id: str,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ConversationListItem]:
        # 这里不返回 Message，列表页只需要会话元数据，避免 N+1 加载整段历史。
        return attach_schedule_ids(self.repo.db, user_id, [
            ConversationListItem.model_validate(item)
            for item in self.repo.list_by_user(user_id, limit=limit, offset=offset)
        ])

    def get_conversation(self, conversation_id: str, user_id: str) -> ConversationResponse | None:
        # 所有读取都通过 repo.get_by_user 收口，避免跨用户访问。
        conversation = self.repo.get_by_user(conversation_id, user_id)
        if not conversation:
            return None
        return attach_schedule_ids(self.repo.db, user_id, [ConversationResponse.model_validate(conversation)])[0]

    def create_conversation(
        self,
        payload: ConversationCreate,
        user_id: str,
        *,
        commit: bool = True,
    ) -> ConversationResponse | None:
        if not self._project_belongs_to_user(payload.project_id, user_id):
            return None

        conversation = Conversation(
            user_id=user_id,
            project_id=payload.project_id,
            title=payload.title,
            model_name=payload.model_name,
            system_prompt=payload.system_prompt,
            context_summary=None,
            context_summary_boundary_message_id=None,
            context_summary_updated_at=None,
        )
        created = self.repo.create(conversation)
        if commit:
            self._commit()
            self.repo.db.refresh(created)
        return ConversationResponse.model_validate(created)

    def update_conversation(
        self,
        conversation_id: str,
        payload: ConversationUpdate,
        user_id: str,
        *,
        commit: bool = True,
    ) -> ConversationResponse | None:
        if "project_id" in payload.model_fields_set:
            # 记忆提交先锁用户再锁会话，项目迁移也遵循同一顺序。
            self.repo.db.scalar(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
        conversation = self.repo.get_by_user(conversation_id, user_id)
        if not conversation:
            return None

        if "project_id" in payload.model_fields_set and not self._project_belongs_to_user(payload.project_id, user_id):
            return None

        if payload.system_prompt is not None or ("project_id" in payload.model_fields_set
                and payload.project_id != conversation.project_id):
            require_interactive(self.repo.db, conversation_id)

        # 只更新用户可编辑字段；上下文摘要、prefix hash 等内部状态不从 PATCH 入口写入。
        if payload.title is not None:
            conversation.title = payload.title
        if payload.system_prompt is not None:
            conversation.system_prompt = payload.system_prompt
        if payload.is_archived is not None:
            conversation.is_archived = payload.is_archived
        if payload.is_pinned is not None:
            conversation.is_pinned = payload.is_pinned
        moved = "project_id" in payload.model_fields_set and conversation.project_id != payload.project_id
        if "project_id" in payload.model_fields_set:
            conversation.project_id = payload.project_id

        updated = self.repo.save(conversation)
        if moved:
            jobs = update(MemoryExtractionJob).where(MemoryExtractionJob.conversation_id == conversation.id,
                                                    MemoryExtractionJob.user_id == user_id)
            self.repo.db.execute(jobs.where(MemoryExtractionJob.status.in_(["pending", "running"])).values(
                status="failed", error_code="conversation_scope_changed", finished_at=datetime.now(timezone.utc),
                lease_owner=None, lease_expires_at=None, fragment_source_ids=None, staged_candidates=None,
                error_message="会话已移出提取范围。"))
            self.repo.db.execute(jobs.where(MemoryExtractionJob.status == "succeeded").values(
                error_code="conversation_scope_changed"))
        if commit:
            self._commit()
            self.repo.db.refresh(updated)
        return attach_schedule_ids(self.repo.db, user_id, [ConversationResponse.model_validate(updated)])[0]

    def delete_conversation(self, conversation_id: str, user_id: str) -> bool:
        self.repo.db.scalar(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
        conversation = self.repo.get_by_user(conversation_id, user_id)
        if not conversation:
            return False
        protect_schedule(self.repo.db, conversation_id=conversation_id)
        try:
            # RAG 检索日志需要保留用于观测，但不能继续指向即将删除的会话/消息。
            # 断链和删除必须在同一个事务里提交，避免只完成其中一半。
            KnowledgeRetrievalLogRepository(self.repo.db).detach_conversation_links(
                conversation_id=conversation.id,
                user_id=user_id,
                commit=False,
            )
            self.repo.db.execute(delete(MemoryExtractionJob).where(
                MemoryExtractionJob.user_id == user_id, MemoryExtractionJob.conversation_id == conversation.id))
            self.repo.delete(conversation)
            self.repo.db.commit()
        except Exception:
            self.repo.db.rollback()
            raise
        return True

    def _commit(self) -> None:
        try:
            self.repo.db.commit()
        except Exception:
            self.repo.db.rollback()
            raise
