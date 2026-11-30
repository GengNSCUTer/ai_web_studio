"""限定 Store 生命周期，并在删除事务中登记私有文件回收。"""

from alembic import op

revision = "20261130_05"
down_revision = "20261130_04"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE aiws_graph.export_cleanup (
        storage_key text PRIMARY KEY, available_at timestamptz NOT NULL DEFAULT now(),
        attempts integer NOT NULL DEFAULT 0)""")
    op.execute("CREATE INDEX ix_export_cleanup_due ON aiws_graph.export_cleanup(available_at, storage_key)")
    op.execute("""CREATE INDEX ix_store_background_count ON aiws_graph.store (prefix COLLATE "C")
        WHERE value->>'kind'='tool_result' AND value->>'owner_type'='agent'""")
    op.execute("""CREATE INDEX ix_store_visible_recent ON aiws_graph.store (prefix COLLATE "C", created_at DESC,key DESC)
        WHERE value->>'kind' IN ('tool_result','document_evidence','document_draft','rendered_file','document_export','document_delivery')""")
    op.execute("""CREATE INDEX ix_store_result_run ON aiws_graph.store
        (prefix, (value->>'owner_type'), (value->>'owner'), created_at, key)""")
    op.execute("""CREATE FUNCTION aiws_graph.enqueue_deleted_export() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE path text;
        BEGIN
          IF (OLD.value->>'payload') IS JSON OBJECT THEN
            path := (OLD.value->>'payload')::jsonb->>'storage_key';
          END IF;
          IF path IS NOT NULL THEN
            INSERT INTO aiws_graph.export_cleanup(storage_key) VALUES (path)
              ON CONFLICT (storage_key) DO UPDATE SET available_at=now();
          END IF;
          RETURN OLD;
        END; $$""")
    op.execute("""CREATE TRIGGER aiws_cleanup_deleted_export AFTER DELETE ON aiws_graph.store
        FOR EACH ROW WHEN (OLD.prefix LIKE 'agent-results.%' AND OLD.value->>'kind'='rendered_file')
        EXECUTE FUNCTION aiws_graph.enqueue_deleted_export()""")
    op.execute("""CREATE FUNCTION aiws_graph.delete_result_scope() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE owner_prefix text;
        BEGIN
          IF TG_TABLE_NAME = 'projects' THEN
            DELETE FROM aiws_graph.store WHERE prefix='agent-results.' || OLD.user_id || '.' || OLD.id;
          ELSE
            owner_prefix := 'agent-results.' || OLD.id;
            DELETE FROM aiws_graph.store WHERE prefix COLLATE "C" >= owner_prefix || '.'
              AND prefix COLLATE "C" < owner_prefix || '/';
          END IF;
          RETURN OLD;
        END; $$""")
    for table in ("projects", "users"):
        op.execute(f"""CREATE TRIGGER aiws_delete_result_scope AFTER DELETE ON public.{table}
            FOR EACH ROW EXECUTE FUNCTION aiws_graph.delete_result_scope()""")
    # 删除会话或项目时回收其后台 Run。修订属于文件，继续保留。
    for table, column, parent, action in (
        ("file_revisions", "source_run_id", "agent_runs", "SET NULL"),
        ("agent_runs", "conversation_id", "conversations", "CASCADE"),
        ("agent_runs", "project_id", "projects", "CASCADE"),
    ):
        name = f"{table}_{column}_fkey"
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(name, table, parent, [column], ["id"], ondelete=action)
    # 收口升级前已失去归属的记录。文件删除仍通过上面的事务队列。
    op.execute("""DELETE FROM aiws_graph.store s WHERE s.prefix LIKE 'agent-results.%' AND NOT EXISTS (
          SELECT 1 FROM public.chat_runs c LEFT JOIN public.projects p ON p.id=c.project_id
          WHERE s.value->>'owner_type'='chat' AND c.id=s.value->>'owner'
            AND s.prefix='agent-results.' || c.user_id || '.' || coalesce(c.project_id,'global')
            AND (c.project_id IS NULL OR p.user_id=c.user_id)) AND NOT EXISTS (
          SELECT 1 FROM public.agent_runs r WHERE s.value->>'owner_type'='agent' AND r.id=s.value->>'owner'
            AND s.prefix='agent-results.' || r.user_id || '.' || coalesce(r.project_id,'global'))""")


def downgrade():
    raise RuntimeError("产物已随业务归属清理，回退请恢复升级前备份。")
