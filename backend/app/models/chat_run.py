"""Chat任务与可重放事件；消息仍是最终回答的正式记录。"""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ChatRun(Base):
    __tablename__ = "chat_runs"
    __table_args__ = (
        UniqueConstraint("schedule_id", "scheduled_at", name="uq_chat_run_schedule"),
        Index("ix_chat_runs_mode_queue", "execution_mode", "status", "created_at", "id"),
        UniqueConstraint("user_id", "client_request_id", name="uq_chat_run_request"),
        UniqueConstraint("assistant_message_id", "generation_id", name="uq_chat_run_generation"),
        Index("ix_chat_runs_claim", "status", "created_at"),
        Index("ix_chat_runs_user_status", "user_id", "status"),
        Index("ix_chat_runs_conversation", "conversation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    tool_runtime_version: Mapped[str | None] = mapped_column(String(48), nullable=True)
    tool_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tool_progress_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_message_id: Mapped[str] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    assistant_message_id: Mapped[str] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    generation_id: Mapped[str] = mapped_column(String(36))
    client_request_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), default="queued")
    execution_mode: Mapped[str] = mapped_column(String(16), default="interactive", server_default="interactive")
    lease_mode: Mapped[str] = mapped_column(String(16), default="interactive", server_default="interactive")
    source: Mapped[str] = mapped_column(String(16), default="chat", server_default="chat")
    schedule_id: Mapped[str | None] = mapped_column(String(36))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    public_progress_json: Mapped[str | None] = mapped_column(Text)
    request_json: Mapped[str] = mapped_column(Text)
    phase: Mapped[str] = mapped_column(String(32), default="queued")
    content: Mapped[str] = mapped_column(Text, default="")
    reasoning_content: Mapped[str] = mapped_column(Text, default="")
    sources_json: Mapped[str] = mapped_column(Text, default="[]")
    agent_wait_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_json: Mapped[str] = mapped_column(Text, default="{}")
    citation_audit_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_sequence: Mapped[int] = mapped_column(Integer, default=0)
    events_pruned_through: Mapped[int] = mapped_column(Integer, default=0)
    event_bytes: Mapped[int] = mapped_column(Integer, default=0)
    model_attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_output_tokens: Mapped[int] = mapped_column(Integer)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_version: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    queued_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ChatRunEvent(Base):
    __tablename__ = "chat_run_events"
    __table_args__ = (UniqueConstraint("run_id", "sequence", name="uq_chat_run_event_sequence"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("chat_runs.id", ondelete="CASCADE"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    event_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChatRunMemoryTrigger(Base):
    """回答完成时登记的待扫描轮次，消费后删除。"""

    __tablename__ = "chat_run_memory_triggers"
    run_id: Mapped[str] = mapped_column(ForeignKey("chat_runs.id", ondelete="CASCADE"), primary_key=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    memory_enabled: Mapped[bool] = mapped_column(Boolean)
    automatic_enabled: Mapped[bool] = mapped_column(Boolean)
