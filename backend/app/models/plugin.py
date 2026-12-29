"""插件安装与项目启用分离；外部提交不能自行变成审核通过。"""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PluginInstallation(Base):
    __tablename__ = "plugin_installations"
    __table_args__ = (UniqueConstraint("user_id", "plugin_key", name="uq_plugin_user_key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    plugin_key: Mapped[str] = mapped_column(String(128))
    release_id: Mapped[str] = mapped_column(String(36))
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PluginRelease(Base):
    """保存安装时服务器审核过的版本，回滚仍重新核验当前能力。"""

    __tablename__ = "plugin_releases"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    plugin_key: Mapped[str] = mapped_column(String(128))
    version: Mapped[str] = mapped_column(String(32))
    manifest_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProjectPlugin(Base):
    __tablename__ = "project_plugins"
    __table_args__ = (UniqueConstraint("project_id", "plugin_key", name="uq_project_plugin"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    plugin_key: Mapped[str] = mapped_column(String(128))
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class PluginSubmission(Base):
    __tablename__ = "plugin_submissions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    source_url: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="pending_review")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SandboxSession(Base):
    __tablename__ = "sandbox_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[str | None] = mapped_column(String(36))
    authorization_json: Mapped[str] = mapped_column(Text)
    remote_id: Mapped[str | None] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    workspace_version: Mapped[int] = mapped_column(Integer, default=0)
    committed_version: Mapped[int | None] = mapped_column(Integer)


class SandboxWorkspaceFile(Base):
    __tablename__ = "sandbox_workspace_files"

    session_id: Mapped[str] = mapped_column(ForeignKey("sandbox_sessions.id", ondelete="CASCADE"), primary_key=True)
    path: Mapped[str] = mapped_column(String(240), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(Integer)


class SandboxJob(Base):
    __tablename__ = "sandbox_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[str | None] = mapped_column(ForeignKey("sandbox_sessions.id", ondelete="SET NULL"), index=True)
    plugin_key: Mapped[str] = mapped_column(String(128))
    release_id: Mapped[str] = mapped_column(String(36))
    script_key: Mapped[str] = mapped_column(String(240))
    status: Mapped[str] = mapped_column(String(32), default="awaiting_approval", index=True)
    submission_kind: Mapped[str] = mapped_column(String(16), default="approval", server_default="approval")
    execution_backend: Mapped[str] = mapped_column(String(16), default="opensandbox", index=True)
    remote_sandbox_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    remote_command_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    command_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan_json: Mapped[str] = mapped_column(Text)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(String(256), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_version: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SandboxWorkerState(Base):
    __tablename__ = "sandbox_worker_states"
    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[str] = mapped_column(String(24))
    detail: Mapped[str] = mapped_column(String(256))
    runtime_policy_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PluginPublication(Base):
    """目录里的发行版，独立于用户安装时保存的快照。"""

    __tablename__ = "plugin_publications"
    __table_args__ = (UniqueConstraint("plugin_key", "version", name="uq_plugin_publication_version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    plugin_key: Mapped[str] = mapped_column(String(128), index=True)
    version: Mapped[str] = mapped_column(String(32))
    # 删除项目时仍保留原范围，避免历史发行转为普通插件。使用前另查项目所有权。
    followup_project_id: Mapped[str | None] = mapped_column(String(36))
    followup_sources: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    visibility: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24), index=True)
    manifest_json: Mapped[str] = mapped_column(Text)
    reviewer_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    review_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
