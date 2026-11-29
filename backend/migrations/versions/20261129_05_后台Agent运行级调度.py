"""后台 Agent 以 Run 领取，调用步骤只保存业务回执。"""

from alembic import op
import sqlalchemy as sa

revision = "20261129_05"
down_revision = "20261129_04"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM agent_runs
        WHERE runtime_kind='durable_tool_workflow' AND status IN ('queued','running'))
    """)):
        raise RuntimeError("请使用旧 Worker 排空后台工具任务后再升级运行级调度。")
    op.alter_column("agent_outbox_events", "step_id", existing_type=sa.String(36), nullable=True)
    op.create_index("uq_agent_outbox_run_delivery", "agent_outbox_events", ["run_id"], unique=True,
                    postgresql_where=sa.text("step_id IS NULL"))
    op.execute("""ALTER TABLE aiws_graph.runtime_threads DROP CONSTRAINT ck_graph_run_owner,
        ADD CONSTRAINT ck_graph_run_owner CHECK (
            (chat_run_id IS NOT NULL AND run_id IS NULL AND step_id IS NULL)
            OR (chat_run_id IS NULL AND run_id IS NOT NULL
                AND (step_id IS NOT NULL OR runtime_key = 'background-run')))
    """)
    for column in ("lease_owner", "lease_expires_at", "heartbeat_at"):
        op.drop_column("agent_steps", column)
    op.alter_column("agent_worker_heartbeats", "current_step_id", new_column_name="current_run_id")


def downgrade():
    raise RuntimeError("后台 Run 检查点不能由旧 Worker 读取，请从升级前备份恢复。")
