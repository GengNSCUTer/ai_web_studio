"""保存有界沙箱授权与已完成工作的文件快照。"""

from alembic import op
import sqlalchemy as sa

revision = "20261203_01"
down_revision = "20261202_01"


def upgrade():
    # 从空库升级时，早期 LangGraph 迁移在同一事务调整过 search_path。
    op.execute(sa.text("SET LOCAL search_path TO public"))
    op.alter_column("sandbox_jobs", "script_key", existing_type=sa.String(64), type_=sa.String(240))
    op.create_table(
        "sandbox_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.String(36)),
        sa.Column("authorization_json", sa.Text(), nullable=False),
        sa.Column("remote_id", sa.String(128)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("workspace_version", sa.Integer(), nullable=False),
        sa.Column("committed_version", sa.Integer()),
    )
    for name in ("user_id", "project_id", "expires_at"):
        op.create_index(f"ix_sandbox_sessions_{name}", "sandbox_sessions", [name])
    op.create_table(
        "sandbox_workspace_files",
        sa.Column("session_id", sa.String(36), sa.ForeignKey("sandbox_sessions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("path", sa.String(240), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
    )
    op.add_column("sandbox_jobs", sa.Column("session_id", sa.String(36), sa.ForeignKey("sandbox_sessions.id", ondelete="SET NULL")))
    op.create_index("ix_sandbox_jobs_session_id", "sandbox_jobs", ["session_id"])
    op.execute(sa.text("DELETE FROM sandbox_worker_states"))


def downgrade():
    op.drop_index("ix_sandbox_jobs_session_id", table_name="sandbox_jobs")
    op.drop_column("sandbox_jobs", "session_id")
    op.drop_table("sandbox_workspace_files")
    op.drop_table("sandbox_sessions")
