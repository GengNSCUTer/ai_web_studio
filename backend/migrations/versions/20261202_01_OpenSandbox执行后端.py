"""切换沙箱运行时，保留已交付的历史结果。"""

from alembic import op
import sqlalchemy as sa

revision = "20261202_01"
down_revision = "20261130_05"


def upgrade():
    op.add_column("sandbox_worker_states", sa.Column("runtime_policy_json", sa.Text(), nullable=True))
    op.add_column("sandbox_jobs", sa.Column("remote_sandbox_id", sa.String(128), nullable=True))
    op.add_column("sandbox_jobs", sa.Column("remote_command_id", sa.String(128), nullable=True))
    op.execute(sa.text("""UPDATE sandbox_jobs SET status = 'failed', lease_version = lease_version + 1,
        error = '沙箱已升级，请重新预览并确认。' WHERE execution_backend <> 'opensandbox'
        AND status NOT IN ('succeeded', 'failed', 'cancelled')"""))
    op.execute(sa.text("DELETE FROM sandbox_worker_states"))


def downgrade():
    op.drop_column("sandbox_worker_states", "runtime_policy_json")
    op.drop_column("sandbox_jobs", "remote_command_id")
    op.drop_column("sandbox_jobs", "remote_sandbox_id")
