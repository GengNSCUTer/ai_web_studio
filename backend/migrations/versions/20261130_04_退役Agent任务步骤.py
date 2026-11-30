"""终态历史转为只读摘要。活动执行由新的原生 Task 恢复。"""

from alembic import op
import sqlalchemy as sa

revision = "20261130_04"
down_revision = "20261130_03"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    if db.scalar(sa.text("""SELECT EXISTS (SELECT 1 FROM public.chat_runs WHERE lease_version > 0
            AND status IN ('queued','running','waiting_tool','cancel_requested')) OR EXISTS
        (SELECT 1 FROM public.agent_runs WHERE runtime_kind='durable_tool_workflow' AND status IN ('queued','running'))""")):
        raise RuntimeError("请先排空已领取的聊天与后台 Run，再升级原生工具 Task。")
    op.execute("""WITH archived AS (
        SELECT s.run_id, jsonb_agg(jsonb_build_object('id', s.id, 'run_id', s.run_id, 'sequence', s.sequence,
            'call_id', s.call_id, 'tool_key', s.tool_key, 'arguments_hash', s.arguments_hash,
            'status', s.status, 'attempt', s.attempts, 'max_attempts', s.max_attempts, 'lease_version', s.lease_version,
            'error_code', s.error_code, 'error_message', s.error_message, 'arguments_json', s.arguments_json,
            'result_json', s.result_json, 'depends_on_json', s.depends_on_json, 'result_bindings_json', s.result_bindings_json,
            'available_at', extract(epoch FROM s.available_at), 'dead_lettered_at', extract(epoch FROM s.dead_lettered_at),
            'finished_at', extract(epoch FROM s.finished_at), 'started_at', extract(epoch FROM s.started_at)) ORDER BY s.sequence) AS calls
        FROM public.agent_steps s WHERE s.run_id IS NOT NULL GROUP BY s.run_id
    ) UPDATE public.agent_runs r SET planner_state_json = (coalesce(r.planner_state_json, '{}')::jsonb ||
        jsonb_build_object(CASE WHEN r.runtime_kind='durable_tool_workflow' THEN 'completed_calls' ELSE 'legacy_calls' END,
        archived.calls))::text FROM archived WHERE archived.run_id=r.id""")
    op.execute("""WITH receipts AS (
        SELECT s.chat_run_id, jsonb_object_agg(s.id, jsonb_build_object('id',s.id,'sequence',s.sequence,
            'call_id',s.call_id,'tool_key',s.tool_key,'status',s.status,'attempts',s.attempts,'max_attempts',s.max_attempts,
            'arguments_json',s.arguments_json,'arguments_hash',s.arguments_hash,'result_json',s.result_json,
            'lease_version',s.lease_version)) AS items
        FROM public.agent_steps s WHERE s.chat_run_id IS NOT NULL AND
          (s.result_json::jsonb ? 'business_receipt' OR EXISTS (SELECT 1 FROM aiws_graph.store t
              WHERE t.value->>'invocation'=s.id AND t.value->>'kind'='rendered_file'))
        GROUP BY s.chat_run_id
    ) UPDATE public.chat_runs r SET tool_progress_json = (coalesce(r.tool_progress_json,'{}')::jsonb ||
        jsonb_build_object('operations', receipts.items))::text FROM receipts WHERE receipts.chat_run_id=r.id""")
    for schema, table in (("public", "agent_outbox_events"), ("aiws_graph", "runtime_threads")):
        for fk in sa.inspect(db).get_foreign_keys(table, schema=schema):
            if fk["referred_table"] == "agent_steps":
                op.drop_constraint(fk["name"], table, schema=schema, type_="foreignkey")
    op.drop_table("agent_steps", schema="public")


def downgrade():
    raise RuntimeError("工具状态已切换到原生 Task，回退请恢复升级前备份。")
