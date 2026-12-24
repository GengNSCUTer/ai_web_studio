from datetime import datetime, timedelta, timezone
from uuid import uuid4
from types import SimpleNamespace

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.orm import Session, load_only, selectinload

from app.models.conversation import Conversation
from app.models.message import Message


class MessageGenerationConflict(RuntimeError):
    """同一会话已有尚未收口的 assistant generation。"""

    code = "generation_in_progress"

    def __init__(self) -> None:
        super().__init__("当前会话已有回答正在生成，请等待完成或停止后再试。")


class ContextHistory(list):
    """标记按摘要批次和近期窗口读取的历史，不改变列表调用接口。"""


class MessageRepository:
    """消息数据访问层。

    Message 的权限锚点是 conversation_id。Repository 不知道当前用户是谁，
    因此 route/service 必须在调用前先确认 conversation 属于 current_user。
    """

    def __init__(self, db: Session):
        self.db = db

    def list_by_conversation(self, conversation_id: str) -> list[Message]:
        stmt = select(Message).where(Message.conversation_id == conversation_id).order_by(*self.order_columns())
        return list(self.db.scalars(stmt).all())

    RECENT_CONTEXT_LIMIT = 24
    SUMMARY_BATCH_LIMIT = 48

    @staticmethod
    def freeze_context_history(rows):
        """提交前复制值，避免 expire_on_commit 把有界批次变成逐条 ORM 重读。"""
        frozen = ContextHistory(SimpleNamespace(id=row.id, role=row.role, content=row.content,
            generation_id=row.generation_id, status=row.status, sequence=getattr(row, "sequence", None),
            origin=getattr(row, "origin", "chat"),
            attachments=[SimpleNamespace(kind=item.kind, storage_path=item.storage_path,
                mime_type=item.mime_type) for item in row.attachments]) for row in rows)
        frozen.through_message_id = getattr(rows, "through_message_id", None)
        frozen.has_backlog = getattr(rows, "has_backlog", False)
        frozen.pending_count = getattr(rows, "pending_count", 0)
        return frozen

    @staticmethod
    def _order_key(row):
        created = row.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return row.sequence or 0, created, row.id

    @staticmethod
    def _sql_order_key():
        return tuple_(func.coalesce(Message.sequence, 0), Message.created_at, Message.id)

    @staticmethod
    def order_columns(*, descending=False):
        if descending:
            return Message.sequence.desc().nulls_last(), Message.created_at.desc(), Message.id.desc()
        return Message.sequence.asc().nulls_first(), Message.created_at.asc(), Message.id.asc()

    def list_for_context(self, conversation, *, exclude_message_id=None, attachments=True,
                         through_message_id=None) -> ContextHistory:
        """近期 24 条 + 最早待摘要 48 条 + 边界；不跳过积压、不加载整段正文。"""
        cid = conversation.id
        stmt = select(Message).where(Message.conversation_id == cid)
        if through_message_id:
            anchor = self.db.execute(select(Message.created_at, Message.sequence, Message.id).where(
                Message.conversation_id == cid, Message.id == through_message_id)).first()
            if anchor is None:
                return ContextHistory()
            stmt = stmt.where(self._sql_order_key() <= self._order_key(anchor))
        if exclude_message_id:
            stmt = stmt.where(Message.id != exclude_message_id)
        stmt = stmt.options(load_only(Message.id, Message.conversation_id, Message.role, Message.content, Message.generation_id,
                                     Message.status, Message.created_at, Message.sequence, Message.origin))
        if attachments:
            stmt = stmt.options(selectinload(Message.attachments))
        recent = list(self.db.scalars(stmt.order_by(*self.order_columns(descending=True)).limit(self.RECENT_CONTEXT_LIMIT)))
        if not recent:
            return ContextHistory()
        boundary_id = getattr(conversation, "context_summary_boundary_message_id", None)
        boundary = self.db.scalar(stmt.where(Message.id == boundary_id)) if boundary_id else None
        pending = stmt.where(self._sql_order_key() < self._order_key(recent[-1]))
        if boundary:
            pending = pending.where(self._sql_order_key() > self._order_key(boundary))
        pending = list(self.db.scalars(pending.order_by(*self.order_columns()).limit(self.SUMMARY_BATCH_LIMIT + 1))) if len(recent) == self.RECENT_CONTEXT_LIMIT else []
        has_backlog = len(pending) > self.SUMMARY_BATCH_LIMIT
        pending = pending[:self.SUMMARY_BATCH_LIMIT]
        rows = {row.id: row for row in [*pending, *recent, *([boundary] if boundary else [])]}
        result = ContextHistory(sorted(rows.values(), key=self._order_key))
        result.through_message_id = through_message_id
        result.has_backlog = has_backlog
        result.pending_count = len(pending)
        return result

    def summary_history(self, conversation_id, *, through, boundary=None, attachments=False):
        key = self._sql_order_key()
        stmt = select(Message).where(Message.conversation_id == conversation_id,
            Message.role.in_(["user", "assistant"]), Message.status != "streaming",
            key < self._order_key(through))
        if boundary is not None:
            stmt = stmt.where(key > self._order_key(boundary))
        if attachments:
            stmt = stmt.options(selectinload(Message.attachments))
        return stmt

    def message_key(self, conversation_id, message_id):
        return self.db.execute(select(Message.id, Message.sequence, Message.created_at).where(
            Message.conversation_id == conversation_id, Message.id == message_id)).one_or_none()

    def latest_user_before(self, assistant) -> Message | None:
        """重生成不能把摘要批次中的旧用户误认成本轮问题；单独按顺序查最近用户。"""
        return self.db.scalar(select(Message).where(Message.conversation_id == assistant.conversation_id,
            Message.role == "user", self._sql_order_key() < self._order_key(assistant)).order_by(
                *self.order_columns(descending=True)).limit(1))

    def create(self, message: Message) -> Message:
        # Repository 只 flush；一轮聊天可能还要同时写会话、附件和 assistant 占位消息。
        self._assign_sequence_if_needed(message)
        self.db.add(message)
        self.db.flush()
        self.db.refresh(message)
        return message

    def history_snapshot(
        self, conversation_id: str, *, exclude_message_id: str | None = None
    ) -> list[tuple[str, str, str, str | None]]:
        """直接读取数据库列，避免身份映射中的旧 ORM 对象掩盖历史变更。"""
        stmt = select(Message.id, Message.role, Message.content, Message.generation_id).where(
            Message.conversation_id == conversation_id
        )
        if exclude_message_id is not None:
            stmt = stmt.where(Message.id != exclude_message_id)
        stmt = stmt.order_by(*self.order_columns())
        return [tuple(row) for row in self.db.execute(stmt).all()]

    def invalidate_summary_for_changes(
        self, conversation: Conversation | None, message_ids: list[str]
    ) -> None:
        """调用方先锁定会话；历史修改与摘要失效必须在同一事务提交。"""
        if conversation is None or not message_ids:
            return
        from app.services.conversation_summary_service import ConversationSummaryService
        ConversationSummaryService(self.db).invalidate(conversation, message_ids)

    def save(self, message: Message) -> Message:
        # 这里只登记变更；流式完成/失败等业务边界由 MessageService 提交。
        self._assign_sequence_if_needed(message)
        self.db.add(message)
        self.db.flush()
        self.db.refresh(message)
        return message

    def _assign_sequence_if_needed(self, message: Message) -> None:
        if getattr(message, "sequence", None) is not None:
            return
        conversation_id = getattr(message, "conversation_id", None)
        if not conversation_id:
            return
        # 同一会话串行分配序号，水位和消息同事务提交。
        allocation = self.db.execute(select(Conversation.message_sequence_high_water,
            Conversation.memory_scan_cursor, Conversation.memory_extraction_cursor)
            .where(Conversation.id == conversation_id).with_for_update()).one()
        current_max = self.db.scalar(select(func.max(Message.sequence)).where(Message.conversation_id == conversation_id))
        message.sequence = max(*allocation, current_max or 0) + 1
        self.db.execute(update(Conversation).where(Conversation.id == conversation_id)
            .values(message_sequence_high_water=message.sequence))

    def fill_missing_sequences(self, conversation: Conversation) -> bool:
        """在会话锁内补齐旧消息序号，优先保留编号和既有游标。"""
        scope = Message.conversation_id == conversation.id
        missing = list(self.db.scalars(select(Message.id).where(scope, Message.sequence.is_(None))
            .order_by(Message.created_at, Message.id)))
        if not missing:
            return False
        first, last = self.db.execute(select(func.min(Message.sequence), func.max(Message.sequence)).where(scope)).one()
        cursor = max(conversation.memory_scan_cursor or 0, conversation.memory_extraction_cursor or 0)
        water = max(conversation.message_sequence_high_water or 0, last or 0, cursor)
        # 尚未扫描的混合历史若没有足够的前缀位置，整体移入新号段，保持现有阅读顺序。
        start = 0
        if cursor:
            start = water
        elif first is not None and first <= len(missing):
            start = water
            shift = start + len(missing)
            self.db.execute(update(Message).where(scope, Message.sequence.is_not(None))
                .values(sequence=Message.sequence + shift))
            water = last + shift
        if first is not None and cursor:
            self.invalidate_summary_for_changes(conversation, missing)
        for number, message_id in enumerate(missing, start + 1):
            self.db.execute(update(Message).where(Message.id == message_id).values(sequence=number))
        conversation.message_sequence_high_water = max(water, start + len(missing))
        return True

    def lock_conversation(self, conversation_id: str) -> Conversation | None:
        """锁定会话聚合根，仅覆盖准备/状态切换的短事务。"""

        return self.db.scalars(
            select(Conversation)
            .where(Conversation.id == conversation_id)
            .execution_options(populate_existing=True)
            .with_for_update()
            .limit(1)
        ).first()

    def lock_message(self, message_id: str, conversation_id: str | None = None) -> Message | None:
        stmt = select(Message).where(Message.id == message_id)
        if conversation_id:
            stmt = stmt.where(Message.conversation_id == conversation_id)
        return self.db.scalars(
            stmt.execution_options(populate_existing=True).with_for_update().limit(1)
        ).first()

    def ensure_no_active_streaming(self, conversation_id: str) -> None:
        """在创建新轮次前阻止同一会话出现两个并行 generation。"""

        if not self.lock_conversation(conversation_id):
            return
        active_ids = list(
            self.db.scalars(
                select(Message.id)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.role == "assistant",
                    Message.status == "streaming",
                )
                .with_for_update()
            ).all()
        )
        if active_ids:
            raise MessageGenerationConflict()

    def save_generation_result(
        self,
        *,
        message_id: str,
        generation_id: str,
        content: str,
        reasoning_content: str | None,
        external_sources: str | None,
        status: str,
        citation_audit: str | None = None,
    ) -> bool:
        """使用 message id + generation token 做一次条件更新。

        返回 False 表示该 generation 已被新的请求接管；调用者不得再写消息或
        为旧 generation 创建完成后的副作用。
        """

        updated_at = datetime.now(timezone.utc)
        # Keep a stale generation from rolling back unrelated work already
        # staged in the caller's unit of work. The outer transaction remains
        # available for the caller to commit or roll back explicitly.
        with self.db.begin_nested() as savepoint:
            result = self.db.execute(
                update(Message)
                .where(Message.id == message_id, Message.generation_id == generation_id)
                .values(
                    content=content,
                    reasoning_content=reasoning_content,
                    external_sources=external_sources,
                    citation_audit=citation_audit,
                    status=status,
                    updated_at=updated_at,
                )
            )
            if result.rowcount != 1:
                savepoint.rollback()
                return False
        return True

    def mark_generation_failed(self, *, message_id: str, generation_id: str) -> bool:
        return self.save_generation_result(
            message_id=message_id,
            generation_id=generation_id,
            content="",
            reasoning_content=None,
            external_sources=None,
            status="failed",
        )

    def get_by_id_and_conversation(self, message_id: str, conversation_id: str) -> Message | None:
        # 永远不要只按 message_id 查公开资源；必须带 conversation_id 防止跨会话访问。
        stmt = (
            select(Message)
            .where(Message.id == message_id, Message.conversation_id == conversation_id)
            .limit(1)
        )
        return self.db.scalars(stmt).first()

    def list_by_ids_and_conversation(self, conversation_id: str, message_ids: list[str]) -> list[Message]:
        # 批量操作不能信任客户端提交的 message_ids。先用 conversation_id 收口，
        # 后续删除、RAG 日志断链等副作用都只能使用这里确认过归属的消息。
        if not message_ids:
            return []
        stmt = select(Message).where(
            Message.conversation_id == conversation_id,
            Message.id.in_(message_ids),
        ).order_by(*self.order_columns()).execution_options(
            populate_existing=True)
        return list(self.db.scalars(stmt).all())

    def mark_stale_streaming_messages(self, conversation_id: str) -> int:
        # 前端切会话/服务重启可能留下 streaming 消息。读取消息列表时顺手把长时间未更新的流式消息标失败，
        # 避免用户永远看到“模型正在思考”。15 分钟是保守阈值，防止误伤真实慢请求。
        stale_before = datetime.now(timezone.utc) - timedelta(minutes=15)
        from app.models.chat_run import ChatRun
        managed = select(ChatRun.id).where(ChatRun.assistant_message_id == Message.id,
            ChatRun.generation_id == Message.generation_id,
            ChatRun.status.in_(("queued", "running", "waiting_tool", "cancel_requested"))).exists()
        stmt = select(Message).where(
            Message.conversation_id == conversation_id,
            Message.role == "assistant",
            Message.status == "streaming",
            ~managed,
        ).with_for_update()
        messages = list(self.db.scalars(stmt).all())
        if not messages:
            return 0

        stale_messages: list[Message] = []
        for message in messages:
            reference_time = message.updated_at or message.created_at
            if reference_time.tzinfo is None:
                reference_time = reference_time.replace(tzinfo=timezone.utc)
            if reference_time > stale_before:
                continue

            message.status = "failed"
            # Fence a still-running producer that outlived the self-healing
            # threshold. Its late completion must fail the generation CAS rather
            # than resurrecting this message as done.
            message.generation_id = str(uuid4())
            if not (message.content or "").strip():
                message.content = ""
            stale_messages.append(message)

        if not stale_messages:
            return 0

        self.db.flush()
        return len(stale_messages)

    def delete(self, message: Message) -> None:
        self.db.delete(message)
        self.db.flush()

    def bulk_delete(self, conversation_id: str, message_ids: list[str]) -> int:
        # bulk_delete 仍然按 conversation_id 收口，传入其他会话的 message_id 不会被删除。
        if not message_ids:
            return 0

        messages = self.list_by_ids_and_conversation(conversation_id, message_ids)
        for message in messages:
            self.db.delete(message)
        self.db.flush()
        return len(messages)

    def delete_by_conversation(self, conversation_id: str) -> int:
        # 当前主要给内部清理使用；Conversation ORM cascade 已经能处理普通会话删除。
        stmt = select(Message).where(Message.conversation_id == conversation_id)
        messages = list(self.db.scalars(stmt).all())
        for message in messages:
            self.db.delete(message)
        self.db.flush()
        return len(messages)
