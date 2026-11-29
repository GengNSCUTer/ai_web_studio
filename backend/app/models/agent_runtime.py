from datetime import datetime
import json
from uuid import uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.id", deferrable=True, initially="DEFERRED"), nullable=True, index=True)
    assistant_message_id: Mapped[str | None] = mapped_column(
        ForeignKey("messages.id", deferrable=True, initially="DEFERRED"), nullable=True, index=True)
    # 已交付文件的保存审批及迁移前任务链接可追溯到聊天。
    chat_run_id: Mapped[str | None] = mapped_column(
        ForeignKey("chat_runs.id", ondelete="CASCADE"), nullable=True, unique=True, index=True)
    # file_edit / durable_tool_workflow。运行类型让恢复器知道如何解释 checkpoint，
    # 不能再把所有 Run 都假定为单一文件 Diff。
    runtime_kind: Mapped[str] = mapped_column(String(48), default="file_edit", index=True)
    status: Mapped[str] = mapped_column(String(32), default="running", index=True)
    input_json: Mapped[str] = mapped_column(Text, default="{}")
    planner_state_json: Mapped[str] = mapped_column(Text, default="{}")
    idempotency_key: Mapped[str] = mapped_column(String(192), unique=True, index=True)
    state_version: Mapped[int] = mapped_column(Integer, default=1)
    max_steps: Mapped[int] = mapped_column(Integer, default=12)
    current_step: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentStep(Base):
    __tablename__ = "agent_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_agent_steps_run_sequence"),
        UniqueConstraint("run_id", "call_id", name="uq_agent_steps_run_call"),
        UniqueConstraint("chat_run_id", "sequence", name="uq_agent_steps_chat_sequence"),
        UniqueConstraint("chat_run_id", "call_id", name="uq_agent_steps_chat_call"),
        CheckConstraint("(run_id IS NULL) <> (chat_run_id IS NULL)", name="ck_agent_steps_run_owner"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    chat_run_id: Mapped[str | None] = mapped_column(ForeignKey("chat_runs.id", ondelete="CASCADE"))
    sequence: Mapped[int] = mapped_column(Integer)
    call_id: Mapped[str] = mapped_column(String(128))
    tool_key: Mapped[str] = mapped_column(String(160), index=True)
    arguments_json: Mapped[str] = mapped_column(Text)
    arguments_hash: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="planned", index=True)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    depends_on_json: Mapped[str] = mapped_column(Text, default="[]")
    result_bindings_json: Mapped[str] = mapped_column(Text, default="[]")
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_version: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentRunAuditEvent(Base):
    """业务状态转换的审计记录，不参与图恢复。"""

    __tablename__ = "agent_run_audit_events"
    __table_args__ = (UniqueConstraint("run_id", "state_version", name="uq_agent_run_audit_event_version"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_sequence: Mapped[int] = mapped_column(Integer)
    state_version: Mapped[int] = mapped_column(Integer)
    details_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def event_types(self) -> list[str]:
        """从历史和当前记录中读取事件名，不公开其他详情字段。"""
        try:
            records = json.loads(self.details_json or "[]")
        except ValueError:
            return []
        if not isinstance(records, list):
            return []
        names = []
        for record in records:
            if isinstance(record, dict):
                name = record.get("type") or record.get("event")
                if isinstance(name, str) and name:
                    names.append(name)
        return names


class AgentApproval(Base):
    __tablename__ = "agent_approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_id: Mapped[str] = mapped_column(ForeignKey("agent_steps.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    action: Mapped[str] = mapped_column(String(64))
    arguments_hash: Mapped[str] = mapped_column(String(64))
    nonce_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    decision_mode: Mapped[str] = mapped_column(String(32), default="user_confirmation")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FileRevision(Base):
    __tablename__ = "file_revisions"
    __table_args__ = (UniqueConstraint("project_file_id", "revision_number", name="uq_file_revision_number"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    project_file_id: Mapped[str] = mapped_column(ForeignKey("project_files.id", ondelete="CASCADE"), index=True)
    revision_number: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    parsed_text: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(64), default="system")
    source_run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"), nullable=True)
    source_step_id: Mapped[str | None] = mapped_column(ForeignKey("agent_steps.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PatchDraft(Base):
    __tablename__ = "patch_drafts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_id: Mapped[str] = mapped_column(ForeignKey("agent_steps.id", ondelete="CASCADE"), unique=True, index=True)
    project_file_id: Mapped[str] = mapped_column(ForeignKey("project_files.id", ondelete="CASCADE"), index=True)
    base_revision_id: Mapped[str] = mapped_column(ForeignKey("file_revisions.id"))
    base_content_hash: Mapped[str] = mapped_column(String(64))
    old_string: Mapped[str] = mapped_column(Text)
    new_string: Mapped[str] = mapped_column(Text)
    proposed_content_hash: Mapped[str] = mapped_column(String(64))
    diff_text: Mapped[str] = mapped_column(Text)
    arguments_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="proposed", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentArtifact(Base):
    """Immutable structured result of a durable Tool Step.

    Prompt only receives a compact summary or a later explicit read. The complete,
    redacted result remains tied to Run/Step for result binding and recovery.
    """

    __tablename__ = "agent_artifacts"
    __table_args__ = (
        CheckConstraint("(run_id IS NULL) <> (chat_run_id IS NULL)", name="ck_agent_artifacts_run_owner"),
        CheckConstraint("step_id IS NOT NULL OR (chat_run_id IS NOT NULL AND artifact_type='chat_generation_partial')",
                        name="ck_agent_artifacts_invocation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    chat_run_id: Mapped[str | None] = mapped_column(ForeignKey("chat_runs.id", ondelete="CASCADE"), index=True)
    step_id: Mapped[str | None] = mapped_column(ForeignKey("agent_steps.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    artifact_type: Mapped[str] = mapped_column(String(64), default="tool_result")
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    preview: Mapped[str] = mapped_column(Text)
    content_json: Mapped[str] = mapped_column(Text)
    char_count: Mapped[int] = mapped_column(Integer, default=0)
    prompt_state: Mapped[str] = mapped_column(String(32), default="stored", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


    @property
    def owner_run_id(self) -> str:
        return self.chat_run_id or self.run_id


class AgentOutboxEvent(Base):
    """PostgreSQL-backed delivery intent for an Agent Step.

    A later Redis/Kafka publisher can consume this table at-least-once. The first
    durable slice intentionally has the worker claim it directly, so creation of a
    Run, Step and delivery intent still commits atomically.
    """

    __tablename__ = "agent_outbox_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    event_key: Mapped[str] = mapped_column(String(192), unique=True, index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True)
    step_id: Mapped[str] = mapped_column(ForeignKey("agent_steps.id", ondelete="CASCADE"), index=True)
    event_type: Mapped[str] = mapped_column(String(64), default="agent_step.requested")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    lease_version: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AgentWorkerHeartbeat(Base):
    __tablename__ = "agent_worker_heartbeats"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(36), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="idle")
    current_step_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
