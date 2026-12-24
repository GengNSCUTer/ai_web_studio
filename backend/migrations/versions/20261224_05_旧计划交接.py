"""保留旧计划交接前状态和专属会话，不自动切换任何计划。"""

from alembic import op
import sqlalchemy as sa

revision = '20261224_05'
down_revision = '20261224_04'


def upgrade():
    op.create_table('personal_handoffs',
        sa.Column('task_id', sa.String(36), sa.ForeignKey('personal_tasks.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('conversation_id', sa.String(36), nullable=False, unique=True),
        sa.Column('original_scope', sa.JSON(), nullable=False),
        sa.Column('original_progress', sa.Text(), nullable=False),
        sa.Column('original_status', sa.String(24), nullable=False),
        sa.Column('original_next_run_at', sa.DateTime(timezone=True)),
        sa.Column('original_updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('transferred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('returned_at', sa.DateTime(timezone=True)))
    op.create_index('ix_personal_handoffs_user_id', 'personal_handoffs', ['user_id'])


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM personal_handoffs LIMIT 1')):
        raise RuntimeError('存在旧计划交接历史，禁止丢弃原始记录。归属回退请用 workspace_handoff --rollback。')
    op.drop_table('personal_handoffs')
