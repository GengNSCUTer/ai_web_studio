"""公开检索策略、独立主题与按版本限制的工作区授权。"""
from alembic import op
import sqlalchemy as sa

revision = '20261224_04'
down_revision = '20261224_03'


def upgrade():
    op.add_column('workspace_agent_policies', sa.Column('public_research_enabled', sa.Boolean(), nullable=False, server_default='false'))
    op.add_column('personal_tasks', sa.Column('public_query', sa.String(160)))
    op.add_column('personal_grants', sa.Column('project_id', sa.String(36)))
    op.add_column('personal_grants', sa.Column('tool_snapshot', sa.JSON()))


def downgrade():
    if op.get_bind().scalar(sa.text("""SELECT 1 FROM personal_tasks WHERE scheduler='workspace'
            AND (public_query IS NOT NULL OR json_array_length(urls)>0 OR delivery IS DISTINCT FROM 'conversation')
            UNION ALL SELECT 1 FROM personal_grants WHERE project_id IS NOT NULL OR tool_snapshot IS NOT NULL LIMIT 1""")):
        raise RuntimeError('降级前请先归档已启用公开研究的计划')
    op.drop_column('personal_grants', 'tool_snapshot')
    op.drop_column('personal_grants', 'project_id')
    op.drop_column('personal_tasks', 'public_query')
    op.drop_column('workspace_agent_policies', 'public_research_enabled')
