"""排空已领取的旧格式聊天后启用独立的图通道。"""

from alembic import op
import sqlalchemy as sa

revision = "20261129_04"
down_revision = "20261129_03"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM chat_runs
            WHERE lease_version > 0 AND status IN ('queued','running','waiting_tool','cancel_requested')
              AND tool_runtime_version IS DISTINCT FROM 'langgraph_chat_tools_v4'
        )
    """)):
        raise RuntimeError("仍有已领取的旧格式聊天运行，请先排空任务或处理等待审批再执行迁移。")


def downgrade():
    raise RuntimeError("旧版 Worker 无法读取新版 Agent 图状态，请使用升级前的数据库快照。")
