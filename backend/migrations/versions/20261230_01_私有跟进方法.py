"""方法固定到计划选中的安装版本，来源留在发行记录中。"""

from alembic import op
import sqlalchemy as sa

revision = '20261230_01'
down_revision = '20261229_01'


def upgrade():
    op.add_column('plugin_publications', sa.Column('followup_project_id', sa.String(36)))
    op.add_column('plugin_publications', sa.Column('followup_sources', sa.JSON(none_as_null=True)))
    for table in ('followup_states', 'followup_checks'):
        op.add_column(table, sa.Column('method_release_id', sa.String(36), sa.ForeignKey('plugin_releases.id')))


def downgrade():
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM plugin_publications WHERE followup_project_id IS NOT NULL
            OR followup_sources IS NOT NULL)
        OR EXISTS (SELECT 1 FROM followup_states WHERE method_release_id IS NOT NULL)
        OR EXISTS (SELECT 1 FROM followup_checks WHERE method_release_id IS NOT NULL)
    """)):
        raise RuntimeError('已有私有跟进方法，禁止降级移除项目范围。请停用学习并保留历史。')
    op.drop_column('followup_checks', 'method_release_id')
    op.drop_column('followup_states', 'method_release_id')
    op.drop_column('plugin_publications', 'followup_sources')
    op.drop_column('plugin_publications', 'followup_project_id')
