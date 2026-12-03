"""将工作副本正文移出数据库并持久化命令期限。"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_02"
down_revision = "20261203_01"


def upgrade():
    op.add_column("sandbox_workspace_files", sa.Column("storage_key", sa.Text()))
    op.add_column("sandbox_workspace_files", sa.Column("size_bytes", sa.Integer()))
    op.alter_column("sandbox_workspace_files", "data", existing_type=sa.LargeBinary(), nullable=True)
    op.add_column("sandbox_jobs", sa.Column("command_deadline_at", sa.DateTime(timezone=True)))
    op.add_column("file_revisions", sa.Column("binary_digest", sa.String(64)))
    op.execute("""CREATE FUNCTION aiws_graph.retire_private_file() RETURNS trigger
      LANGUAGE plpgsql AS $$ BEGIN
        IF TG_OP = 'UPDATE' THEN
          IF NEW.storage_key IS NOT DISTINCT FROM OLD.storage_key THEN
            RETURN NULL;
          END IF;
        END IF;
        IF OLD.storage_key ~ ('^' || TG_ARGV[0] || '/[A-Za-z0-9_-]+/artifact-[A-Za-z0-9_-]+[.][a-z0-9]+$') THEN
          INSERT INTO aiws_graph.export_cleanup(storage_key, available_at)
          VALUES (OLD.storage_key, now()+interval '5 minutes') ON CONFLICT DO NOTHING;
        END IF;
        RETURN NULL;
      END $$""")
    for table, namespace in (("sandbox_workspace_files", "_sandbox_workspace/[A-Za-z0-9_-]+"),
                             ("project_files", "[A-Za-z0-9_-]+/project_documents"),
                             ("knowledge_documents", "[A-Za-z0-9_-]+/project_documents")):
        op.execute(f"""CREATE TRIGGER retire_private_file AFTER DELETE OR UPDATE OF storage_key ON {table}
          FOR EACH ROW EXECUTE FUNCTION aiws_graph.retire_private_file('{namespace}')""")


def downgrade():
    raise RuntimeError("工作副本正文已移至私有存储，回退需恢复升级前备份。")
