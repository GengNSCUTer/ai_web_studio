"""聊天交互与后台执行模式、计划触发和公开进度投影。"""

from alembic import op
import sqlalchemy as sa

revision = "20261224_02"
down_revision = "20261224_01"


def upgrade():
    for name, default in (("execution_mode", "interactive"), ("lease_mode", "interactive"), ("source", "chat")):
        op.add_column("chat_runs", sa.Column(name, sa.String(16), server_default=default, nullable=False))
    op.add_column("chat_runs", sa.Column("schedule_id", sa.String(36)))
    op.add_column("chat_runs", sa.Column("scheduled_at", sa.DateTime(timezone=True)))
    op.add_column("chat_runs", sa.Column("public_progress_json", sa.Text()))
    op.create_unique_constraint("uq_chat_run_schedule", "chat_runs", ["schedule_id", "scheduled_at"])
    op.create_index("ix_chat_runs_mode_queue", "chat_runs", ["execution_mode", "status", "created_at", "id"])


def downgrade():
    # 旧 Worker 无法识别后台租约或计划范围，未结束运行不可降级后重放。
    if op.get_bind().scalar(sa.text("""SELECT 1 FROM chat_runs
            WHERE (execution_mode='background' OR source='schedule')
              AND status IN ('queued','running','waiting_tool','cancel_requested') LIMIT 1""")):
        raise RuntimeError("请先等待后台和计划运行结束，再降级运行模式")
    op.drop_index("ix_chat_runs_mode_queue", table_name="chat_runs")
    op.drop_constraint("uq_chat_run_schedule", "chat_runs", type_="unique")
    for name in ("public_progress_json", "scheduled_at", "schedule_id", "source", "lease_mode", "execution_mode"):
        op.drop_column("chat_runs", name)
