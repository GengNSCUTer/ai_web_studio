"""持久化 Chat 工具等待、沙箱后端和插件发行。"""

import sqlalchemy as sa
from alembic import op

revision = "20261129_01"
down_revision = "20261127_04"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("chat_runs", sa.Column("agent_wait_json", sa.Text(), nullable=True))
    op.add_column("sandbox_jobs", sa.Column("execution_backend", sa.String(16), server_default="docker", nullable=False))
    dialect = op.get_context().dialect.name
    expression = "plan_json::json ->> 'backend'" if dialect == "postgresql" else "json_extract(plan_json, '$.backend')"
    op.execute(sa.text(f"UPDATE sandbox_jobs SET execution_backend = 'bubblewrap' WHERE {expression} = 'bubblewrap'"))
    op.create_index("ix_sandbox_jobs_execution_backend", "sandbox_jobs", ["execution_backend"])
    op.create_table("plugin_publications",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("plugin_key", sa.String(128), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("manifest_json", sa.Text(), nullable=False),
        sa.Column("reviewer_id", sa.String(36), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("review_reason", sa.String(500), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("plugin_key", "version", name="uq_plugin_publication_version"))
    for name in ("user_id", "plugin_key", "status"):
        op.create_index(f"ix_plugin_publications_{name}", "plugin_publications", [name])


def downgrade():
    op.drop_table("plugin_publications")
    op.drop_index("ix_sandbox_jobs_execution_backend", table_name="sandbox_jobs")
    op.drop_column("sandbox_jobs", "execution_backend")
    op.drop_column("chat_runs", "agent_wait_json")
