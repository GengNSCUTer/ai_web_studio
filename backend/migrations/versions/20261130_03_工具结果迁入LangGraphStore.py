"""保留历史下载和结果引用，把旧工具结果迁入 LangGraph Store。"""

from alembic import op
from langgraph.store.postgres import PostgresStore

revision = "20261130_03"
down_revision = "20261130_02"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    bind.exec_driver_sql("SET LOCAL search_path TO aiws_graph, public")
    bind.exec_driver_sql("CREATE TABLE store_migrations (v integer PRIMARY KEY)")
    for version, script in enumerate(PostgresStore.MIGRATIONS):
        # 迁移与数据导入在同一个事务内完成。新仓库尚无并发访问。
        bind.exec_driver_sql(script.replace(" CONCURRENTLY", ""))
        bind.exec_driver_sql("INSERT INTO store_migrations(v) VALUES (%s)", (version,))
    bind.exec_driver_sql("""INSERT INTO aiws_graph.store(prefix, key, value, created_at, updated_at)
        SELECT 'agent-results.' || a.user_id || '.' || coalesce(c.project_id, r.project_id, 'global'), a.id,
            jsonb_build_object('id',a.id,'owner',coalesce(a.chat_run_id,a.run_id),
                'owner_type',case when a.chat_run_id is not null then 'chat' else 'agent' end,
                'invocation',a.step_id,'kind',a.artifact_type,'preview',a.preview,
                'payload',a.content_json,'digest',a.content_hash,'state',a.prompt_state),
            a.created_at,a.created_at
        FROM public.agent_artifacts a LEFT JOIN public.chat_runs c ON c.id=a.chat_run_id
        LEFT JOIN public.agent_runs r ON r.id=a.run_id""")
    bind.exec_driver_sql("""CREATE INDEX ix_aiws_store_agent_owner
        ON aiws_graph.store ((value->>'owner'), (value->>'owner_type'))
        WHERE prefix LIKE 'agent-results.%%'""")
    bind.exec_driver_sql("""CREATE FUNCTION aiws_graph.delete_owned_results() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          DELETE FROM aiws_graph.store WHERE prefix LIKE 'agent-results.%%' AND value->>'owner'=OLD.id
            AND value->>'owner_type'=TG_ARGV[0];
          RETURN OLD;
        END; $$""")
    bind.exec_driver_sql("""CREATE TRIGGER aiws_delete_chat_results AFTER DELETE ON public.chat_runs
        FOR EACH ROW EXECUTE FUNCTION aiws_graph.delete_owned_results('chat')""")
    bind.exec_driver_sql("""CREATE TRIGGER aiws_delete_agent_results AFTER DELETE ON public.agent_runs
        FOR EACH ROW EXECUTE FUNCTION aiws_graph.delete_owned_results('agent')""")
    bind.exec_driver_sql("DROP TABLE public.agent_artifacts")


def downgrade():
    raise RuntimeError("结果已迁入 LangGraph Store，回退请恢复升级前备份。")
