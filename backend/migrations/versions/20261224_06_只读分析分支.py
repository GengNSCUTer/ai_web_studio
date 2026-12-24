"""可选的父运行预算与一次性只读分析分支。"""

from alembic import op
import sqlalchemy as sa

revision = '20261224_06'
down_revision = '20261224_05'


def upgrade():
    op.add_column('chat_runs', sa.Column('branch_requests', sa.Integer()))
    op.add_column('chat_runs', sa.Column('branch_tools', sa.Integer()))
    op.create_table('chat_branches',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('run_id', sa.String(36), sa.ForeignKey('chat_runs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('result', sa.JSON()),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('lease_owner', sa.String(128)),
        sa.Column('lease_version', sa.Integer(), nullable=False),
        sa.Column('lease_expires_at', sa.DateTime(timezone=True)),
        sa.Column('error_code', sa.String(64)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('finished_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint('position BETWEEN 1 AND 3', name='ck_chat_branch_position'),
        sa.UniqueConstraint('run_id', 'position', name='uq_chat_branch_position'))
    op.create_index('ix_chat_branches_claim', 'chat_branches', ['status', 'created_at', 'id'])


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT 1 FROM chat_runs WHERE branch_requests IS NOT NULL LIMIT 1')):
        raise RuntimeError('存在已开启并行分析的运行，禁止丢弃预算与历史。请关闭开关并保留表。')
    op.drop_table('chat_branches')
    op.drop_column('chat_runs', 'branch_tools')
    op.drop_column('chat_runs', 'branch_requests')
