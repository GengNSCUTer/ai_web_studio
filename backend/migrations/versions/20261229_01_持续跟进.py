"""持续跟进保留初始委托、当前条件和每次检查的结果。"""

from alembic import op
import sqlalchemy as sa

revision = '20261229_01'
down_revision = '20261224_06'


def upgrade():
    op.add_column('personal_tasks', sa.Column('followup_spec', sa.JSON(none_as_null=True)))
    op.create_table('followup_states',
        sa.Column('task_id', sa.String(36), sa.ForeignKey('personal_tasks.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('review_from_version', sa.Integer(), nullable=False),
        sa.Column('criteria', sa.Text(), nullable=False),
        sa.Column('prior_decision', sa.Text(), nullable=False),
        sa.Column('pending_question', sa.Text(), nullable=False),
        sa.Column('snooze_until', sa.DateTime(timezone=True)),
        sa.Column('last_success_run_id', sa.String(36), sa.ForeignKey('chat_runs.id', ondelete='SET NULL')))
    op.create_table('followup_checks',
        sa.Column('run_id', sa.String(36), sa.ForeignKey('chat_runs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('task_id', sa.String(36), sa.ForeignKey('personal_tasks.id', ondelete='CASCADE'), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('outcome', sa.String(24)),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('events', sa.JSON(), nullable=False),
        sa.Column('sources', sa.JSON(), nullable=False),
        sa.Column('feedback', sa.JSON(), nullable=False),
        sa.Column('handled', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.create_index('ix_followup_checks_task_created', 'followup_checks', ['task_id', 'created_at', 'run_id'])


def downgrade():
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM personal_tasks WHERE delivery = 'followup' OR followup_spec IS NOT NULL)
            OR EXISTS (SELECT 1 FROM followup_states) OR EXISTS (SELECT 1 FROM followup_checks)
    """)):
        raise RuntimeError('已有持续跟进记录，禁止降级删除。请关闭跟进开关并保留历史。')
    op.drop_table('followup_checks')
    op.drop_table('followup_states')
    op.drop_column('personal_tasks', 'followup_spec')
