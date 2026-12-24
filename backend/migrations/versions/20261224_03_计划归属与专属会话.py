"""计划与旧 Worker 分区，已存在记录默认留在旧 Worker。"""

from alembic import op
import sqlalchemy as sa

revision = '20261224_03'
down_revision = '20261224_02'


def upgrade():
    op.add_column('personal_tasks', sa.Column('scheduler', sa.String(16), nullable=False, server_default='legacy'))
    op.add_column('personal_tasks', sa.Column('weekday', sa.Integer()))
    op.add_column('personal_tasks', sa.Column('source_conversation_id', sa.String(36)))
    op.add_column('personal_tasks', sa.Column('conversation_id', sa.String(36),
                  sa.ForeignKey('conversations.id', ondelete='SET NULL')))
    op.add_column('personal_tasks', sa.Column('delivery', sa.String(24)))
    op.create_index('ux_personal_task_conversation', 'personal_tasks', ['conversation_id'], unique=True)
    op.create_index('ix_personal_task_scheduler', 'personal_tasks', ['user_id', 'scheduler', 'status', 'next_run_at'])


def downgrade():
    # 删除归属字段后，旧 Worker 会把新计划当作旧任务，禁止自动接管。
    if op.get_bind().scalar(sa.text("SELECT 1 FROM personal_tasks WHERE scheduler <> 'legacy' LIMIT 1")):
        raise RuntimeError('请先核对并归档新计划，禁止将其自动降级为旧任务')
    op.drop_index('ix_personal_task_scheduler', table_name='personal_tasks')
    op.drop_index('ux_personal_task_conversation', table_name='personal_tasks')
    for name in ('delivery', 'conversation_id', 'source_conversation_id', 'weekday', 'scheduler'):
        op.drop_column('personal_tasks', name)
