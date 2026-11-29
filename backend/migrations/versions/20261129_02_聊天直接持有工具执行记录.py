"""将聊天图线程、实际调用和产物直接归属 ChatRun。"""

from alembic import op
import sqlalchemy as sa

revision = "20261129_02"
down_revision = "20261129_01"
branch_labels = None
depends_on = None

NATIVE_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


def upgrade():
    op.add_column("chat_runs", sa.Column("project_id", sa.String(36), nullable=True))
    op.add_column("chat_runs", sa.Column("tool_runtime_version", sa.String(48), nullable=True))
    op.add_column("chat_runs", sa.Column("tool_finished_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("chat_runs", sa.Column("tool_progress_json", sa.Text(), nullable=True))
    op.execute("""UPDATE chat_runs c SET project_id=v.project_id
        FROM conversations v WHERE v.id=c.conversation_id""")
    op.execute("""UPDATE chat_runs c SET project_id=r.project_id, tool_runtime_version=r.input_json::jsonb->>'runtime_engine',
        tool_finished_at=CASE WHEN r.status='succeeded' THEN r.finished_at END,
        tool_progress_json=r.planner_state_json
        FROM agent_runs r WHERE r.chat_run_id=c.id AND r.runtime_kind='chat_tool_workflow'
          AND r.input_json::jsonb->>'generation_id'=c.generation_id""")

    for table in ("agent_steps", "agent_artifacts"):
        op.add_column(table, sa.Column("chat_run_id", sa.String(36), nullable=True))
        op.create_foreign_key(f"fk_{table}_chat_run", table, "chat_runs", ["chat_run_id"], ["id"], ondelete="CASCADE")
        op.alter_column(table, "run_id", existing_type=sa.String(36), nullable=True)
        op.create_check_constraint(f"ck_{table}_run_owner", table, "(run_id IS NULL) <> (chat_run_id IS NULL)")
    op.create_index("ix_agent_artifacts_chat_run_id", "agent_artifacts", ["chat_run_id"])
    op.create_unique_constraint("uq_agent_steps_chat_sequence", "agent_steps", ["chat_run_id", "sequence"])
    op.create_unique_constraint("uq_agent_steps_chat_call", "agent_steps", ["chat_run_id", "call_id"])
    op.alter_column("agent_artifacts", "step_id", existing_type=sa.String(36), nullable=True)
    op.create_check_constraint("ck_agent_artifacts_invocation", "agent_artifacts",
        "step_id IS NOT NULL OR (chat_run_id IS NOT NULL AND artifact_type='chat_generation_partial')")
    op.execute("""UPDATE agent_artifacts a SET run_id=NULL, chat_run_id=r.chat_run_id,
                   step_id=CASE WHEN a.artifact_type='chat_generation_partial' THEN NULL ELSE a.step_id END
        FROM agent_runs r WHERE r.id=a.run_id AND r.runtime_kind='chat_tool_workflow' AND r.chat_run_id IS NOT NULL""")
    op.execute("""UPDATE agent_steps s SET run_id=NULL, chat_run_id=r.chat_run_id
        FROM agent_runs r WHERE r.id=s.run_id AND r.runtime_kind='chat_tool_workflow' AND r.chat_run_id IS NOT NULL
          AND s.sequence>0 AND s.tool_key<>'agent.artifacts.save_to_workspace'""")

    op.execute("""ALTER TABLE aiws_graph.runtime_threads ADD COLUMN chat_run_id VARCHAR(36)
        UNIQUE REFERENCES public.chat_runs(id) ON DELETE CASCADE""")
    op.execute("""ALTER TABLE aiws_graph.runtime_threads
        ALTER COLUMN run_id DROP NOT NULL, ALTER COLUMN step_id DROP NOT NULL,
        ADD CONSTRAINT ck_graph_run_owner CHECK (
            (chat_run_id IS NOT NULL AND run_id IS NULL AND step_id IS NULL)
            OR (chat_run_id IS NULL AND run_id IS NOT NULL AND step_id IS NOT NULL))""")
    for table in NATIVE_TABLES:
        op.execute(f"ALTER TABLE aiws_graph.{table} DROP CONSTRAINT fk_{table}_runtime_thread")
        op.execute(f"ALTER TABLE aiws_graph.{table} ADD CONSTRAINT fk_{table}_runtime_thread "
            "FOREIGN KEY(thread_id) REFERENCES aiws_graph.runtime_threads(thread_id) ON DELETE CASCADE ON UPDATE CASCADE")
    op.execute("""UPDATE aiws_graph.runtime_threads t SET thread_id='chat-run:' || r.chat_run_id,
                   chat_run_id=r.chat_run_id, run_id=NULL, step_id=NULL, runtime_key='chat-run'
        FROM agent_runs r WHERE t.run_id=r.id AND r.runtime_kind='chat_tool_workflow'
          AND r.chat_run_id IS NOT NULL AND t.runtime_key='langgraph_chat_tools_v2'""")
    op.execute("""DELETE FROM agent_steps s USING agent_runs r WHERE s.run_id=r.id
        AND r.runtime_kind='chat_tool_workflow' AND r.chat_run_id IS NOT NULL
        AND s.sequence=0 AND s.call_id='__tool_loop__'""")
    # 历史任务 ID 和保存审批仍供旧链接使用。新聊天只有发起保存审批时才建立审批记录。
    op.execute("""UPDATE agent_runs SET runtime_kind='chat_artifact_approval',
        status=CASE WHEN status='running' THEN 'succeeded' ELSE status END
        WHERE runtime_kind='chat_tool_workflow' AND chat_run_id IS NOT NULL""")


def downgrade():
    raise RuntimeError("直接归属的聊天记录和原生检查点无法降级，请使用升级前的数据库快照恢复。")
