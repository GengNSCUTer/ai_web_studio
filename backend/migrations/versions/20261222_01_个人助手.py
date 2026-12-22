"""个人助手任务、回执、授权和收件箱。"""

import sqlalchemy as sa
from alembic import op

revision = "20261222_01"
down_revision = "20261208_01"


def upgrade():
    op.create_table("personal_events", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table('personal_worker_state',
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('heartbeat', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('user_id')
    )
    op.create_table('personal_tasks',
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('next_run_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('key', sa.String(length=200), nullable=False),
    sa.Column('thread_id', sa.String(length=64), nullable=True),
    sa.Column('goal', sa.Text(), nullable=False),
    sa.Column('project_id', sa.String(length=36), nullable=True),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('schedule', sa.String(length=16), nullable=False),
    sa.Column('timezone', sa.String(length=128), nullable=False),
    sa.Column('at', sa.String(length=5), nullable=True),
    sa.Column('once_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('file_ids', sa.JSON(), nullable=False),
    sa.Column('urls', sa.JSON(), nullable=False),
    sa.Column('report_file_id', sa.String(length=36), nullable=True),
    sa.Column('notify_feishu', sa.Boolean(), nullable=False),
    sa.Column('progress', sa.Text(), nullable=False),
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_personal_task_due', 'personal_tasks', ['user_id', 'status', 'next_run_at'], unique=False)
    op.create_index('ux_personal_task_key', 'personal_tasks', ['user_id', 'key'], unique=True)
    op.create_table('personal_grants',
    sa.Column('recipient', sa.String(length=128), nullable=True),
    sa.Column('action', sa.String(length=32), nullable=False),
    sa.Column('resource_id', sa.String(length=512), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('used', sa.Integer(), nullable=False),
    sa.Column('max_uses', sa.Integer(), nullable=False),
    sa.Column('task_id', sa.String(length=36), nullable=False),
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['task_id'], ['personal_tasks.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('personal_runs',
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('scheduled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease', sa.String(length=36), nullable=True),
    sa.Column('turn', sa.Integer(), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('summary', sa.Text(), nullable=False),
    sa.Column('error', sa.Text(), nullable=False),
    sa.Column("usage", sa.JSON(), nullable=False),
    sa.Column('calls', sa.JSON(), nullable=False),
    sa.Column('pending', sa.String(length=200), nullable=True),
    sa.Column('task_id', sa.String(length=36), nullable=False),
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['task_id'], ['personal_tasks.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_personal_claim', 'personal_runs', ['user_id', 'status', 'lease_until'], unique=False)
    op.create_index('ux_personal_running', 'personal_runs', ['task_id'], unique=True, postgresql_where=sa.text("status IN ('queued','running','approval','tool')"), sqlite_where=sa.text("status IN ('queued','running','approval','tool')"))
    op.create_index('ux_personal_occurrence', 'personal_runs', ['task_id', 'scheduled_at'], unique=True)
    op.create_table('personal_inbox',
    sa.Column('run_id', sa.String(length=36), nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('title', sa.String(length=240), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('call_id', sa.String(length=200), nullable=True),
    sa.Column('deliver_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('recipient', sa.String(length=128), nullable=True),
    sa.Column('grant_id', sa.String(length=36), nullable=True),
    sa.Column('delivery_id', sa.Text(), nullable=True),
    sa.Column('task_id', sa.String(length=36), nullable=False),
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['run_id'], ['personal_runs.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['task_id'], ['personal_tasks.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_personal_delivery', 'personal_inbox', ['user_id', 'deliver_at'], unique=False)

def downgrade():
    op.drop_table("personal_events")
    op.drop_index('ix_personal_delivery', table_name='personal_inbox')
    op.drop_table('personal_inbox')
    op.drop_index('ux_personal_occurrence', table_name='personal_runs')
    op.drop_index('ux_personal_running', table_name='personal_runs', postgresql_where=sa.text("status IN ('queued','running','approval','tool')"), sqlite_where=sa.text("status IN ('queued','running','approval','tool')"))
    op.drop_index('ix_personal_claim', table_name='personal_runs')
    op.drop_table('personal_runs')
    op.drop_table('personal_grants')
    op.drop_index('ux_personal_task_key', table_name='personal_tasks')
    op.drop_index('ix_personal_task_due', table_name='personal_tasks')
    op.drop_table('personal_tasks')
    op.drop_table('personal_worker_state')
