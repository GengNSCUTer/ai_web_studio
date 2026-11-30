"""由文件提案和审批自身保存执行所需信息。"""

from alembic import op
import sqlalchemy as sa

revision = "20261130_02"
down_revision = "20261130_01"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_approvals", sa.Column("target_id", sa.String(36)))
    op.add_column("agent_approvals", sa.Column("result_json", sa.Text()))
    op.add_column("patch_drafts", sa.Column("expected_revision_id", sa.String(36)))
    op.execute("""UPDATE patch_drafts d SET expected_revision_id = s.arguments_json::jsonb->>'expected_revision_id'
        FROM agent_steps s WHERE s.id = d.step_id""")
    op.execute("""UPDATE agent_approvals a SET target_id = s.arguments_json::jsonb->>'artifact_id',
        result_json = s.result_json FROM agent_steps s WHERE s.id = a.step_id
        AND a.action = 'agent.artifacts.save_to_workspace'""")
    constraints = sa.inspect(op.get_bind())
    for table, column in (("agent_approvals", "step_id"), ("patch_drafts", "step_id"),
                          ("file_revisions", "source_step_id")):
        for key in constraints.get_foreign_keys(table):
            if key["constrained_columns"] == [column] and key["referred_table"] == "agent_steps":
                op.drop_constraint(key["name"], table, type_="foreignkey")


def downgrade():
    raise RuntimeError("新版审批由业务资源保存，回退请恢复升级前备份。")
