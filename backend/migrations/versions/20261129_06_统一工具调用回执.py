"""统一工具调用回执前排空仍需使用旧图恢复的运行。"""

from alembic import op
import sqlalchemy as sa

revision = "20261129_06"
down_revision = "20261129_05"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM chat_runs WHERE lease_version > 0
                         AND status IN ('queued','running','waiting_tool','cancel_requested'))
            OR EXISTS (SELECT 1 FROM agent_runs WHERE runtime_kind='durable_tool_workflow'
                         AND status IN ('queued','running'))
    """)):
        raise RuntimeError("请先排空旧版工具运行及等待审批，再升级统一调用回执。")


def downgrade():
    raise RuntimeError("旧 Worker 无法读取统一调用回执，请使用升级前的备份。")
