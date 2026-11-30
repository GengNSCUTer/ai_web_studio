"""排空仍依赖旧版加密参数引用的聊天运行。"""

from alembic import op
import sqlalchemy as sa

revision = "20261130_01"
down_revision = "20261129_06"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM chat_runs WHERE lease_version > 0
                        AND status IN ('queued','running','waiting_tool','cancel_requested'))
    """)):
        raise RuntimeError("请先排空已领取的聊天运行及待处理的工具等待，再升级工具参数引用。")


def downgrade():
    raise RuntimeError("旧 Worker 无法读取新版工具参数引用，请使用升级前的备份。")
