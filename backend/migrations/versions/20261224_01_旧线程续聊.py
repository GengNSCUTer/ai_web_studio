"""保留旧个人线程到会话的一次性映射和消息来源。"""

import sqlalchemy as sa
from alembic import op

revision = "20261224_01"
down_revision = "20261222_01"


def upgrade():
    op.create_table(
        "personal_thread_links",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("thread_id", sa.String(64), primary_key=True),
        sa.Column("conversation_id", sa.String(36), sa.ForeignKey("conversations.id", ondelete="SET NULL"), unique=True),
        sa.Column("imported_pairs", sa.Integer(), nullable=False),
        sa.Column("gap_count", sa.Integer(), nullable=False),
    )
    op.create_index("ix_personal_task_thread", "personal_tasks", ["user_id", "thread_id", "created_at", "id"])
    op.add_column("messages", sa.Column("origin", sa.String(24), nullable=False, server_default="chat"))
    op.add_column("messages", sa.Column("personal_run_id", sa.String(36)))


def downgrade():
    op.drop_column("messages", "personal_run_id")
    op.drop_column("messages", "origin")
    op.drop_index("ix_personal_task_thread", table_name="personal_tasks")
    op.drop_table("personal_thread_links")
