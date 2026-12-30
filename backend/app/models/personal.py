"""个人助手的任务和执行回执。"""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Owned:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PersonalTask(Owned, Base):
    public_query: Mapped[str | None] = mapped_column(String(160))
    __tablename__ = "personal_tasks"

    title: Mapped[str] = mapped_column(String(200))
    scheduler: Mapped[str] = mapped_column(String(16), default="legacy", server_default="legacy")
    weekday: Mapped[int | None]
    # 保留原始来源标识，来源删除不能退化成无来源计划继续运行。
    source_conversation_id: Mapped[str | None] = mapped_column(String(36))
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("conversations.id", ondelete="SET NULL"))
    delivery: Mapped[str | None] = mapped_column(String(24))
    # 保留创建时的参数用于幂等重放，后续反馈仅更新跟进状态。
    followup_spec: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    key: Mapped[str] = mapped_column(String(200))
    thread_id: Mapped[str | None] = mapped_column(String(64))
    goal: Mapped[str] = mapped_column(Text)
    project_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(24), default="active")
    schedule: Mapped[str] = mapped_column(String(16))
    timezone: Mapped[str] = mapped_column(String(128))
    at: Mapped[str | None] = mapped_column(String(5))
    once_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    file_ids: Mapped[list] = mapped_column(JSON)
    urls: Mapped[list] = mapped_column(JSON)
    report_file_id: Mapped[str | None] = mapped_column(String(36))
    notify_feishu: Mapped[bool]
    progress: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (
        Index("ux_personal_task_key", "user_id", "key", unique=True),
        Index("ix_personal_task_thread", "user_id", "thread_id", "created_at", "id"),
        Index("ux_personal_task_conversation", "conversation_id", unique=True),
        Index("ix_personal_task_scheduler", "user_id", "scheduler", "status", "next_run_at"),
        Index("ix_personal_task_due", "user_id", "status", "next_run_at"),
    )


class FollowupState(Base):
    __tablename__ = "followup_states"

    task_id: Mapped[str] = mapped_column(ForeignKey("personal_tasks.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(default=1)
    method_release_id: Mapped[str | None] = mapped_column(ForeignKey("plugin_releases.id"))
    review_from_version: Mapped[int] = mapped_column(default=1)
    criteria: Mapped[str] = mapped_column(Text)
    prior_decision: Mapped[str] = mapped_column(Text, default="")
    pending_question: Mapped[str] = mapped_column(Text, default="")
    # 最近一次需要复核的时间，具体暂缓范围由每张建议的反馈决定。
    snooze_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_run_id: Mapped[str | None] = mapped_column(ForeignKey("chat_runs.id", ondelete="SET NULL"))

    def accepts(self, version: int) -> bool:
        """条件、方法或授权变更会推进下界。普通卡片反馈只推进并发写入版本。"""
        return self.review_from_version <= version <= self.version


class FollowupCheck(Base):
    __tablename__ = "followup_checks"
    method_release_id: Mapped[str | None] = mapped_column(ForeignKey("plugin_releases.id"))
    __table_args__ = (Index("ix_followup_checks_task_created", "task_id", "created_at", "run_id"),)

    run_id: Mapped[str] = mapped_column(ForeignKey("chat_runs.id", ondelete="CASCADE"), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("personal_tasks.id", ondelete="CASCADE"))
    version: Mapped[int]
    outcome: Mapped[str | None] = mapped_column(String(24))
    reason: Mapped[str] = mapped_column(Text, default="")
    events: Mapped[list[dict]] = mapped_column(JSON, default=list)
    sources: Mapped[list[dict]] = mapped_column(JSON, default=list)
    feedback: Mapped[list[dict]] = mapped_column(JSON, default=list)
    handled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TaskChild(Owned):
    task_id: Mapped[str] = mapped_column(ForeignKey("personal_tasks.id", ondelete="CASCADE"))


ACTIVE = ("queued", "running", "approval", "tool")
_live = text("status IN ('queued','running','approval','tool')")


class PersonalRun(TaskChild, Base):
    __tablename__ = "personal_runs"

    status: Mapped[str] = mapped_column(String(24), default="queued")
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[str | None] = mapped_column(String(36))
    turn: Mapped[int] = mapped_column(default=0)
    attempts: Mapped[int] = mapped_column(default=0)
    summary: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    calls: Mapped[dict] = mapped_column(JSON, default=dict)
    pending: Mapped[str | None] = mapped_column(String(200))

    __table_args__ = (
        Index("ux_personal_running", "task_id", unique=True, postgresql_where=_live, sqlite_where=_live),
        Index("ux_personal_occurrence", "task_id", "scheduled_at", unique=True),
        Index("ix_personal_claim", "user_id", "status", "lease_until"),
    )


class PersonalGrant(TaskChild, Base):
    project_id: Mapped[str | None] = mapped_column(String(36))
    tool_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    __tablename__ = "personal_grants"

    recipient: Mapped[str | None] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str] = mapped_column(String(512))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used: Mapped[int] = mapped_column(default=0)
    max_uses: Mapped[int]


class PersonalInbox(TaskChild, Base):
    __tablename__ = "personal_inbox"

    run_id: Mapped[str] = mapped_column(ForeignKey("personal_runs.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24))
    title: Mapped[str] = mapped_column(String(240))
    body: Mapped[str] = mapped_column(Text)
    call_id: Mapped[str | None] = mapped_column(String(200))
    deliver_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)
    recipient: Mapped[str | None] = mapped_column(String(128))
    grant_id: Mapped[str | None] = mapped_column(String(36))
    delivery_id: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_personal_delivery", "user_id", "deliver_at"),)


class PersonalWorkerState(Base):
    __tablename__ = "personal_worker_state"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    heartbeat: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PersonalEvent(Base):
    __tablename__ = "personal_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PersonalThreadLink(Base):
    """删除目标后保留映射，避免重试时重新导入用户已删除的历史。"""
    __tablename__ = "personal_thread_links"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), unique=True)
    imported_pairs: Mapped[int]
    gap_count: Mapped[int]


class PersonalHandoff(Base):
    """只记录旧计划首次交接时的原始值。回退和再次交接复用专属会话。"""
    __tablename__ = 'personal_handoffs'

    task_id: Mapped[str] = mapped_column(ForeignKey('personal_tasks.id', ondelete='CASCADE'), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    # 即使用户删除历史会话也保留标识，不因重试迁移而创建第二份会话。
    conversation_id: Mapped[str] = mapped_column(String(36), unique=True)
    original_scope: Mapped[dict] = mapped_column(JSON)
    original_progress: Mapped[str] = mapped_column(Text)
    original_status: Mapped[str] = mapped_column(String(24))
    original_next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    original_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    transferred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
