"""原生工具 Task 切换前确认已领取的旧聊天运行已经收口。"""

from alembic import op
import sqlalchemy as sa

revision = "20261129_03"
down_revision = "20261129_02"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM chat_runs
            WHERE lease_version > 0 AND status IN ('queued', 'running', 'waiting_tool', 'cancel_requested')
              AND tool_runtime_version IS DISTINCT FROM 'langgraph_chat_tools_v3'
        )
    """)):
        raise RuntimeError("仍有已领取的旧版聊天运行，请先使用旧 Worker 排空任务并处理等待审批，再执行迁移。")

    if connection.scalar(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM agent_runs
            WHERE runtime_kind = 'document_workflow' AND status IN ('queued', 'running', 'waiting_approval')
        )
    """)):
        raise RuntimeError("仍有历史文档任务在执行或等待审批，请先使用旧 Worker 收口后再执行迁移。")


def downgrade():
    raise RuntimeError("新版工具任务写入不同的检查点格式，请使用升级前的数据库快照回退。")
