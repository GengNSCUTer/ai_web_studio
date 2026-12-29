"""真实 PostgreSQL 检查空库升级、历史收编、失败回滚和并发额度。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, TimeoutError
from sqlalchemy.orm import sessionmaker
from alembic.migration import MigrationContext

from app.core.migrations import FIRST_REVISION, require_current_schema, upgrade_database, migration_config
from alembic import command
from app.services.resource_quota_service import ResourceQuotaService
from fastapi import HTTPException


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL 测试环境")
class MigrationPostgresTest(unittest.TestCase):
    def test_followup_upgrade_preserves_existing_schedule_and_protects_history(self):
        from app.models.personal import FollowupState, PersonalTask
        from app.schemas.schedule import Trigger
        from app.services import schedule_service

        def downgrade():
            with self.engine.begin() as conn:
                config = migration_config()
                config.attributes['connection'] = conn
                command.downgrade(config, '20261224_06')

        upgrade_database(self.engine, target='20261224_06')
        with self.engine.begin() as conn:
            self._seed_sequence_conversations(conn)
            conn.execute(text("""
                INSERT INTO personal_tasks
                (id, user_id, key, title, goal, scheduler, conversation_id, delivery, status, schedule, timezone,
                 file_ids, urls, notify_feishu, progress, created_at, updated_at)
                VALUES ('old', 'sequence-user', 'schedule:old', '旧计划', '查看进度', 'workspace', 'seq-a',
                        'conversation', 'active', 'manual', 'Asia/Shanghai', '[]', '[]', false, '', now(), now())
            """))
        upgrade_database(self.engine)
        with self.engine.connect() as conn:
            self.assertTrue(conn.scalar(text("SELECT followup_spec IS NULL FROM personal_tasks WHERE id='old'")))
            self.assertEqual(conn.scalar(text('SELECT count(*) FROM followup_states')), 0)
        downgrade()
        self.assertFalse(inspect(self.engine).has_table('followup_checks'))
        upgrade_database(self.engine)
        sessions = sessionmaker(self.engine, autoflush=False)
        with patch.dict(os.environ, AIWS_PERSONAL_USER_ID='sequence-user', AIWS_PERSONAL_FOLLOWUP='0'):
            with sessions() as db:
                old = schedule_service.detail(db, 'sequence-user', 'old')
                self.assertEqual((old['goal'], old['delivery']), ('查看进度', 'conversation'))
                run = schedule_service.manual(db, 'sequence-user', 'old', Trigger(idempotency_key='retry'))
                self.assertEqual(run['conversation_id'], 'seq-a')
        with sessions.begin() as db:
            # 新建跟进后即使停用，旧程序也不能安全接管它。
            db.add(PersonalTask(id='followup', user_id='sequence-user', key='schedule:followup',
                title='跟进', goal='复查', scheduler='workspace', delivery='followup', schedule='manual',
                status='cancelled', timezone='Asia/Shanghai', file_ids=['file'], urls=[], notify_feishu=False,
                created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
                followup_spec={'criteria': '稳定版'}))
            db.flush()
            db.add(FollowupState(task_id='followup', criteria='稳定版'))
        with self.assertRaisesRegex(RuntimeError, '禁止降级'):
            downgrade()
        require_current_schema(self.engine)
        with sessions() as db:
            state = db.get(FollowupState, 'followup')
            self.assertEqual((state.version, state.review_from_version, state.criteria), (1, 1, '稳定版'))

    @staticmethod
    def _seed_sequence_conversations(conn):
        conn.execute(text("insert into users(id,email) values ('sequence-user','sequence-migration@example.test')"))
        conn.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned) values "
                          "('seq-a','sequence-user','test','test',false,false),"
                          "('seq-b','sequence-user','test','test',false,false)"))

    @staticmethod
    def _insert_sequence(conn, message_id, conversation_id, sequence):
        conn.execute(text("insert into messages(id,conversation_id,generation_id,role,content,status,sequence) "
                          "values (:id,:conversation,:id,'user','迁移样本','done',:sequence)"),
                     {"id": message_id, "conversation": conversation_id, "sequence": sequence})

    def test_chat_mode_upgrade_and_downgrade(self):
        upgrade_database(self.engine, target="20261224_01")
        with self.engine.begin() as conn:
            self._seed_sequence_conversations(conn)
            conn.execute(text("insert into messages(id,conversation_id,role,content,generation_id,status,sequence) values "
                              "('q','seq-a','user','问题','q','done',1), ('a','seq-a','assistant','','g','streaming',2)"))
            conn.execute(text("insert into chat_runs(id,user_id,conversation_id,user_message_id,assistant_message_id,"
                "generation_id,client_request_id,request_json,status,phase,content,reasoning_content,sources_json,context_json,"
                "event_sequence,events_pruned_through,event_bytes,model_attempts,max_output_tokens,lease_version,queued_expires_at) "
                "values ('chat','sequence-user','seq-a','q','a','g','req','{}','waiting_tool','tools','','',"
                "'[]','{}',0,0,0,0,100,1,now())"))
        upgrade_database(self.engine, target="20261224_02")
        schema = inspect(self.engine)
        names = {item["name"]: item for item in schema.get_columns("chat_runs")}
        self.assertIn("interactive", names["execution_mode"]["default"])
        self.assertIn("interactive", names["lease_mode"]["default"])
        self.assertIn("chat", names["source"]["default"])
        self.assertIn(["schedule_id", "scheduled_at"],
                      [row["column_names"] for row in schema.get_unique_constraints("chat_runs")])
        with self.engine.begin() as conn:
            row = conn.execute(text("select execution_mode,lease_mode,source,status,lease_version from chat_runs")).one()
            self.assertEqual(tuple(row), ("interactive", "interactive", "chat", "waiting_tool", 1))
            conn.execute(text("update chat_runs set execution_mode='background'"))

        def downgrade():
            with self.engine.begin() as conn:
                config = migration_config()
                config.attributes["connection"] = conn
                command.downgrade(config, "20261224_01")
        with self.assertRaisesRegex(RuntimeError, "运行结束"):
            downgrade()
        with self.engine.begin() as conn:
            conn.execute(text("update chat_runs set status='cancelled'"))
        downgrade()
        self.assertNotIn("execution_mode", {item["name"] for item in inspect(self.engine).get_columns("chat_runs")})
        upgrade_database(self.engine)
        require_current_schema(self.engine)

    def test_message_sequence_migration_preserves_null_and_adds_scoped_uniqueness(self):
        upgrade_database(self.engine, target="20261124_01")
        with self.engine.begin() as conn:
            self._seed_sequence_conversations(conn)
            for message_id, conversation_id, sequence in (
                ("a1", "seq-a", 1), ("b1", "seq-b", 1), ("old-a", "seq-a", None), ("old-b", "seq-a", None)
            ):
                self._insert_sequence(conn, message_id, conversation_id, sequence)
        upgrade_database(self.engine)
        with self.engine.begin() as conn:
            self.assertEqual(conn.execute(text("select id,sequence from messages order by id")).all(),
                             [("a1", 1), ("b1", 1), ("old-a", None), ("old-b", None)])
            with self.assertRaises(IntegrityError), conn.begin_nested():
                self._insert_sequence(conn, "duplicate", "seq-a", 1)

    def test_message_sequence_migration_rejects_ambiguous_history_without_rewriting_it(self):
        upgrade_database(self.engine, target="20261124_01")
        with self.engine.begin() as conn:
            self._seed_sequence_conversations(conn)
            self._insert_sequence(conn, "first", "seq-a", 1)
            self._insert_sequence(conn, "second", "seq-a", 1)
        with self.assertRaisesRegex(RuntimeError, "重复会话序号"):
            upgrade_database(self.engine)
        with self.engine.connect() as conn:
            self.assertEqual(MigrationContext.configure(conn).get_current_revision(), "20261124_01")
            self.assertEqual(conn.execute(text("select sequence from messages")).scalars().all(), [1, 1])

    def test_concurrent_message_allocation_respects_lock_and_existing_memory_cursors(self):
        from app.models.message import Message
        from app.repositories.message_repo import MessageRepository

        upgrade_database(self.engine)
        with self.engine.begin() as conn:
            self._seed_sequence_conversations(conn)
            self._insert_sequence(conn, "old", "seq-a", 3)
            conn.execute(text("update conversations set memory_scan_cursor=8, memory_extraction_cursor=7 where id='seq-a'"))
        sessions = sessionmaker(self.engine)
        barrier = Barrier(2)

        def insert():
            with sessions.begin() as db:
                barrier.wait(timeout=10)
                return MessageRepository(db).create(Message(conversation_id="seq-a", role="user", content="并发写入")).sequence

        with ThreadPoolExecutor(2) as workers:
            results = [workers.submit(insert) for _ in range(2)]
            self.assertEqual(sorted(result.result(timeout=15) for result in results), [9, 10])

    def test_process_budget_enforces_real_postgres_connection_limit(self):
        from app.core.database_pool import resolve_database_pool_budget

        budget = resolve_database_pool_budget("memory-worker",
            {"POSTGRES_POOL_SIZE": "1", "POSTGRES_MAX_OVERFLOW": "0", "POSTGRES_POOL_TIMEOUT_SECONDS": "1"})
        engine = create_engine(self.engine.url, **budget.sqlalchemy_options())
        self.addCleanup(engine.dispose)
        self.assertEqual(engine.pool.checkedin(), 0)
        with engine.connect() as connection:
            self.assertEqual(connection.scalar(text("show application_name")), "aiws-memory-worker-sql")
            with self.assertRaises(TimeoutError):
                engine.connect()
        with engine.connect() as connection:
            self.assertEqual(connection.scalar(text("select 1")), 1)

    def test_verified_subscription_can_acquire_and_release_quota_with_one_connection(self):
        from functools import partial
        from unittest.mock import patch

        import jwt
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.deps import get_db
        from app.api.routes.chat_runs import router
        from app.core.config import settings
        from app.models.user import User
        from app.schemas.message import ChatStreamRequest
        from app.services.chat_run_service import ChatRunService
        from app.services.resource_quota_service import resource_capacity

        upgrade_database(self.engine)
        engine = create_engine(self.engine.url, pool_size=1, max_overflow=0, pool_timeout=1)
        self.addCleanup(engine.dispose)
        sessions = sessionmaker(engine)
        with sessions() as db:
            user = User(id="single-slot", email="single-slot@example.test")
            db.add(user)
            db.commit()
            service = ChatRunService(db)
            run_id = service.create(user=user, payload=ChatStreamRequest(content="连接池测试")).id
            claim = service.claim_next("test")
            self.assertTrue(service.finish(claim, status="succeeded"))

        def database():
            with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = database
        token = jwt.encode({"sub": "single-slot"}, settings.auth_secret_key, algorithm=settings.auth_algorithm)
        with patch("app.api.resource_limits.resource_capacity",
                   partial(resource_capacity, service=ResourceQuotaService(sessions))), TestClient(app) as client:
            response = client.get(f"/chat/runs/{run_id}/events", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 200)
        self.assertIn('"type": "done"', response.text)
        with engine.connect() as conn:
            self.assertEqual(conn.scalar(text("select count(*) from resource_leases")), 0)

    def test_native_checkpoint_cutover_drains_chat_and_keeps_business_audit(self):
        from app.models.agent_runtime import AgentRun
        from app.models.user import User

        upgrade_database(self.engine, target="20261117_01")
        with sessionmaker(self.engine)() as db:
            db.add(User(id="u", email="cutover@example.test"))
            db.flush()
            db.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned) "
                            "values ('conv','u','迁移','test',false,false)"))
            db.execute(text("insert into messages (id,conversation_id,role,content,generation_id,status) values "
                            "('question','conv','user','问题','q','done'), ('answer','conv','assistant','保留答案','g','done')"))
            # 测试的是旧结构上的迁移，按当时实际存在的列写入任务。
            db.execute(text("insert into chat_runs (id,user_id,conversation_id,user_message_id,assistant_message_id,"
                "generation_id,client_request_id,request_json,status,phase,content,reasoning_content,sources_json,context_json,"
                "event_sequence,events_pruned_through,event_bytes,model_attempts,max_output_tokens,lease_version,queued_expires_at) "
                "values ('chat','u','conv','question','answer','g','request','{}','running','prepare','','',"
                "'[]','{}',0,0,0,0,100,0,now() + interval '1 minute')"))
            for index, kind in enumerate(("chat_tool_workflow", "durable_tool_workflow", "document_workflow", "file_edit")):
                rid = f"run{index}"
                db.add(AgentRun(id=rid, user_id="u", runtime_kind=kind, idempotency_key=rid,
                    chat_run_id="chat" if index == 0 else None, planner_state_json='{"runtime_engine":"kept"}'))
                db.flush()
                db.execute(text("insert into agent_steps (id,run_id,sequence,call_id,tool_key,arguments_json,arguments_hash,"
                    "status,attempts,depends_on_json,result_bindings_json,max_attempts,lease_version) "
                    "values (:id,:id,0,'step','test','{}','','planned',0,'[]','[]',3,0)"), {"id": rid})
                db.execute(text("insert into agent_checkpoints (id,run_id,step_sequence,state_version,planner_state_json,"
                    "observations_json,remaining_budget_json) values (:id,:id,0,1,'old state',:details,'{}')"),
                    {"id": rid, "details": '[{"event":"created"}]'})
            for key in ("langgraph_chat_tools_v1", "langgraph_chat_tools_v2"):
                db.execute(text("insert into aiws_graph.runtime_threads (thread_id,run_id,step_id,runtime_key) "
                    "values (:key,'run0','run0',:key)"), {"key": key})
                db.execute(text("insert into aiws_graph.checkpoints (thread_id,checkpoint_ns,checkpoint_id,type,checkpoint,metadata) "
                    "values (:key,'','1','json','{}','{}')"), {"key": key})
            db.commit()
        with self.assertRaisesRegex(Exception, "Chat尚未排空"):
            upgrade_database(self.engine)
        with self.engine.begin() as c:
            self.assertEqual(MigrationContext.configure(c).get_current_revision(), "20261117_01")
            self.assertEqual(c.scalar(text("select count(*) from agent_checkpoints")), 4)
            c.execute(text("update chat_runs set status='succeeded' where id='chat'"))
        upgrade_database(self.engine,target="20261118_01")
        with self.engine.connect() as c:
            self.assertFalse(inspect(c).has_table("agent_checkpoints"))
            self.assertEqual(c.execute(text("select id,details_json from agent_run_audit_events order by id")).all(),
                             [(f"run{i}", '[{"event":"created"}]') for i in range(1, 4)])
            self.assertEqual(c.execute(text("select thread_id from aiws_graph.checkpoints")).scalars().all(),
                             ["langgraph_chat_tools_v2"])
            self.assertEqual(c.scalar(text("select content from messages where id='answer'")), "保留答案")
            self.assertEqual(c.scalar(text("select planner_state_json from agent_runs where id='run1'")),
                             '{"runtime_engine":"kept"}')

    def test_chat_thread_cutover_preserves_waiting_run_pending_writes_and_approval(self):
        from app.models.agent_runtime import AgentRun

        upgrade_database(self.engine, target="20261129_01")
        with sessionmaker(self.engine)() as db:
            db.execute(text("insert into users(id,email) values ('owner','direct-chat@example.test')"))
            db.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned) "
                            "values ('conv','owner','迁移','test',false,false)"))
            db.execute(text("insert into messages(id,conversation_id,role,content,generation_id,status) values "
                            "('question','conv','user','问题','q','done'), ('answer','conv','assistant','','g','streaming')"))
            db.execute(text("insert into chat_runs(id,user_id,conversation_id,user_message_id,assistant_message_id,"
                "generation_id,client_request_id,request_json,status,phase,content,reasoning_content,sources_json,context_json,"
                "event_sequence,events_pruned_through,event_bytes,model_attempts,max_output_tokens,lease_version,"
                "queued_expires_at,agent_wait_json,deadline_at) "
                "values ('chat','owner','conv','question','answer','g','req','{}','waiting_tool','tools','','',"
                "'[]','{}',0,0,0,0,100,1,now(),:wait,now() + interval '1 hour')"),
                {"wait": '{"refs":[{"id":"approval"}]}'} )
            db.add(AgentRun(id="mirror", user_id="owner", conversation_id="conv", assistant_message_id="answer",
                runtime_kind="chat_tool_workflow", idempotency_key="chat-tools:chat", chat_run_id="chat",
                input_json='{"runtime_engine":"langgraph_chat_tools_v2","generation_id":"g"}',
                planner_state_json='{"planning_tokens":123}'))
            db.flush()
            for step, number, call, tool in (("coord", 0, "__tool_loop__", "runtime.chat_tool_loop"),
                    ("invocation", 1, "1:tool", "agent.artifacts.render"),
                    ("save", 2, "save-artifact:file", "agent.artifacts.save_to_workspace")):
                db.execute(text("insert into agent_steps (id,run_id,sequence,call_id,tool_key,arguments_json,arguments_hash,"
                    "status,attempts,depends_on_json,result_bindings_json,max_attempts,lease_version) "
                    "values (:step,'mirror',:number,:call,:tool,'{}','hash','succeeded',1,'[]','[]',3,1)"),
                    {"step": step, "number": number, "call": call, "tool": tool})
            db.execute(text("insert into agent_approvals(id,run_id,step_id,user_id,action,arguments_hash,status,"
                "decision_mode,expires_at) values ('approval','mirror','save','owner','agent.artifacts.save_to_workspace',"
                "'hash','pending','user_confirmation',now() + interval '1 hour')"))
            for item, step, kind in (("file", "invocation", "rendered_file"), ("partial", "coord", "chat_generation_partial")):
                db.execute(text("insert into agent_artifacts(id,run_id,step_id,user_id,artifact_type,content_hash,preview,"
                    "content_json,char_count,prompt_state) values(:id,'mirror',:step,'owner',:kind,'hash','','{}',2,'stored')"),
                    {"id": item, "step": step, "kind": kind})
            db.execute(text("insert into aiws_graph.runtime_threads(thread_id,run_id,step_id,runtime_key) "
                            "values ('prior-thread','mirror','coord','langgraph_chat_tools_v2')"))
            db.execute(text("insert into aiws_graph.checkpoints(thread_id,checkpoint_ns,checkpoint_id,checkpoint,metadata) "
                            "values ('prior-thread','','head','{}','{}')"))
            db.execute(text("insert into aiws_graph.checkpoint_blobs(thread_id,checkpoint_ns,channel,version,type,blob) "
                            "values ('prior-thread','','plan_state','a','bytes',decode('6f6c64','hex'))"))
            db.execute(text("insert into aiws_graph.checkpoint_writes(thread_id,checkpoint_ns,checkpoint_id,task_id,"
                            "idx,channel,type,blob) values ('prior-thread','','head','pending',0,'route','bytes',decode('6f6c64','hex'))"))
            db.commit()
        upgrade_database(self.engine, target="20261129_02")
        with self.engine.connect() as c:
            self.assertEqual(tuple(c.execute(text("select status, agent_wait_json, tool_progress_json from chat_runs")).one()),
                             ("waiting_tool", '{"refs":[{"id":"approval"}]}', '{"planning_tokens":123}'))
            self.assertEqual(c.execute(text("select id,run_id,chat_run_id from agent_steps order by id")).all(),
                             [("invocation", None, "chat"), ("save", "mirror", None)])
            self.assertEqual(c.execute(text("select id,step_id,chat_run_id from agent_artifacts order by id")).all(),
                             [("file", "invocation", "chat"), ("partial", None, "chat")])
            self.assertEqual(c.scalar(text("select status from agent_approvals where id='approval'")), "pending")
            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                self.assertEqual(c.scalar(text(f"select thread_id from aiws_graph.{table}")), "chat-run:chat")
            self.assertEqual(c.scalar(text("select blob from aiws_graph.checkpoint_writes")), b"old")

        with self.assertRaisesRegex(RuntimeError, "旧版聊天运行"):
            upgrade_database(self.engine)
        with self.engine.begin() as db:
            self.assertEqual(MigrationContext.configure(db).get_current_revision(), "20261129_02")
            db.execute(text("update chat_runs set status='succeeded' where id='chat'"))
        upgrade_database(self.engine, target="20261129_03")
        with self.engine.begin() as db:
            db.execute(text("update chat_runs set status='waiting_tool', tool_runtime_version='langgraph_chat_tools_v3' where id='chat'"))
        with self.assertRaisesRegex(RuntimeError, "旧格式聊天运行"):
            upgrade_database(self.engine)
        with self.engine.begin() as db:
            self.assertEqual(MigrationContext.configure(db).get_current_revision(), "20261129_03")
            db.execute(text("update chat_runs set status='succeeded' where id='chat'"))
        upgrade_database(self.engine)
        with self.engine.connect() as db:
            self.assertEqual(db.scalar(text("select blob from aiws_graph.checkpoint_writes")), b"old")

    def test_tool_task_cutover_requires_historical_document_delivery_to_finish(self):
        from app.models.agent_runtime import AgentRun

        upgrade_database(self.engine, target="20261129_02")
        with sessionmaker(self.engine).begin() as db:
            db.execute(text("insert into users(id,email) values ('doc-owner','doc-migration@example.test')"))
            db.add(AgentRun(id="doc", user_id="doc-owner", runtime_kind="document_workflow",
                status="waiting_approval", idempotency_key="doc"))
        with self.assertRaisesRegex(RuntimeError, "历史文档任务"):
            upgrade_database(self.engine)
        with self.engine.begin() as db:
            self.assertEqual(MigrationContext.configure(db).get_current_revision(), "20261129_02")
            db.execute(text("update agent_runs set status='succeeded' where id='doc'"))
        upgrade_database(self.engine)
        require_current_schema(self.engine)

    def test_protected_argument_cutover_requires_active_chat_to_drain(self):
        upgrade_database(self.engine, target="20261129_06")
        with self.engine.begin() as db:
            db.execute(text("insert into users(id,email) values ('u','args-migration@example.test')"))
            db.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned) "
                            "values ('c','u','迁移','test',false,false)"))
            db.execute(text("insert into messages(id,conversation_id,role,content,generation_id,status,sequence) values "
                            "('q','c','user','测试','q','done',1),('a','c','assistant','','g','streaming',2)"))
            db.execute(text("insert into chat_runs (id,user_id,conversation_id,user_message_id,assistant_message_id,"
                "generation_id,client_request_id,request_json,status,phase,content,reasoning_content,sources_json,context_json,"
                "event_sequence,events_pruned_through,event_bytes,model_attempts,max_output_tokens,lease_version,queued_expires_at) "
                "values ('chat','u','c','q','a','g','request','{}','waiting_tool','prepare','','',"
                "'[]','{}',0,0,0,0,100,1,now() + interval '1 minute')"))
        with self.assertRaisesRegex(RuntimeError, "排空已领取的聊天运行"):
            upgrade_database(self.engine)
        with self.engine.begin() as db:
            self.assertEqual(MigrationContext.configure(db).get_current_revision(), "20261129_06")
            db.execute(text("update chat_runs set status='succeeded' where id='chat'"))
        upgrade_database(self.engine)
        require_current_schema(self.engine)

    def test_background_cutover_requires_pending_runs_to_be_drained(self):
        from app.models.agent_runtime import AgentRun

        upgrade_database(self.engine, target="20261129_04")
        with sessionmaker(self.engine).begin() as db:
            db.execute(text("insert into users(id,email) values ('run-owner','run-migration@example.test')"))
            db.add(AgentRun(id="old-bg", user_id="run-owner", runtime_kind="durable_tool_workflow",
                status="running", idempotency_key="old-bg"))
        with self.assertRaisesRegex(RuntimeError, "排空后台工具任务"):
            upgrade_database(self.engine)
        with self.engine.begin() as db:
            self.assertEqual(MigrationContext.configure(db).get_current_revision(), "20261129_04")
            db.execute(text("update agent_runs set status='succeeded' where id='old-bg'"))
        upgrade_database(self.engine)
        require_current_schema(self.engine)
        with self.engine.connect() as db:
            self.assertEqual(db.scalar(text("select status from agent_runs where id='old-bg'")), "succeeded")
            self.assertFalse(inspect(db).has_table("agent_steps"))

    def test_native_store_cutover_preserves_old_result_identity_and_approval(self):
        import hashlib
        import json

        from app.models.agent_runtime import AgentApproval, AgentRun
        from app.services.agent_artifact_store import AgentArtifactStore

        upgrade_database(self.engine, target="20261130_01")
        payload = '{"content":"迁移前的结果"}'
        digest = hashlib.sha256(payload.encode()).hexdigest()
        sessions = sessionmaker(self.engine)
        with sessions.begin() as db:
            db.execute(text("insert into users(id,email) values ('owner','native-store@example.test')"))
            db.add(AgentRun(id="historical-run", user_id="owner", status="succeeded",
                runtime_kind="durable_tool_workflow", idempotency_key="historical-run"))
            db.flush()
            db.execute(text("""insert into agent_steps(id,run_id,sequence,call_id,tool_key,arguments_json,
                arguments_hash,status,attempts,depends_on_json,result_bindings_json,max_attempts,lease_version,result_json)
                values ('old-call','historical-run',1,'call','agent.artifacts.save_to_workspace',:arguments,
                'digest','succeeded',1,'[]','[]',3,1,:receipt)"""),
                {"arguments": '{"artifact_id":"old-result"}', "receipt": '{"business_receipt":{"status":"applied"}}'})
            db.execute(text("""insert into agent_artifacts(id,run_id,step_id,user_id,artifact_type,content_hash,preview,
                content_json,char_count,prompt_state) values ('old-result','historical-run','old-call','owner',
                'tool_result',:digest,'旧结果',:payload,:length,'stored')"""),
                {"digest": digest, "payload": payload, "length": len(payload)})
            db.execute(text("""insert into agent_approvals(id,run_id,step_id,user_id,action,arguments_hash,status,
                decision_mode,expires_at) values ('old-approval','historical-run','old-call','owner',
                'agent.artifacts.save_to_workspace','digest','consumed','user_confirmation',now())"""))

        upgrade_database(self.engine)
        require_current_schema(self.engine)
        with self.engine.connect() as conn:
            self.assertFalse(inspect(conn).has_table("agent_steps"))
            self.assertFalse(inspect(conn).has_table("agent_artifacts"))
        with sessions.begin() as db:
            run = db.get(AgentRun, "historical-run")
            artifact, = AgentArtifactStore(db).for_run(run)
            self.assertEqual((artifact.id, artifact.step_id, artifact.content_json), ("old-result", "old-call", payload))
            self.assertEqual(AgentArtifactStore(db).get("owner", "old-result"), artifact)
            self.assertIsNone(AgentArtifactStore(db).get("another-user", "old-result"))
            self.assertEqual(json.loads(run.planner_state_json)["completed_calls"][0]["id"], "old-call")
            approval = db.get(AgentApproval, "old-approval")
            self.assertEqual((approval.step_id, approval.target_id), ("old-call", "old-result"))
            self.assertEqual(json.loads(approval.result_json)["business_receipt"]["status"], "applied")
            db.delete(run)
        with sessions() as db:
            self.assertIsNone(AgentArtifactStore(db).get("owner", "old-result"))

    def test_store_scope_upgrade_removes_legacy_orphan_and_schedules_file(self):
        import json

        upgrade_database(self.engine, target="20261130_04")
        path = "owner/chat_exports/deleted-chat/artifact-deleted.md"
        item = {"owner": "deleted-chat", "owner_type": "chat", "kind": "rendered_file",
                "payload": json.dumps({"storage_key": path})}
        with self.engine.begin() as conn:
            conn.execute(text("INSERT INTO aiws_graph.store(prefix,key,value) VALUES "
                              "('agent-results.owner.global','old',CAST(:item AS jsonb))"), {"item": json.dumps(item)})
        upgrade_database(self.engine)
        with self.engine.connect() as conn:
            self.assertEqual(conn.scalar(text("SELECT count(*) FROM aiws_graph.store WHERE key='old'")), 0)
            self.assertEqual(conn.scalar(text("SELECT storage_key FROM aiws_graph.export_cleanup")), path)

    def test_summary_upgrade_keeps_old_summary_and_can_downgrade(self):
        upgrade_database(self.engine,target='20261111_02')
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('summary-u','summary-migrate@example.test')"))
            c.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned,context_summary) "
                "values ('summary-c','summary-u','test','test',false,false,'原摘要')"))
        upgrade_database(self.engine,target='20261117_01')
        with self.engine.connect() as c:
            self.assertEqual(tuple(c.execute(text("select context_summary,context_history_revision from conversations "
                "where id='summary-c'")).one()),('原摘要',0))
            self.assertTrue(inspect(c).has_table('conversation_summary_jobs'))
            self.assertTrue(inspect(c).has_table('conversation_summary_checkpoints'))
        with self.engine.begin() as c:
            config=migration_config()
            config.attributes['connection']=c
            command.downgrade(config,'20261111_02')
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select context_summary from conversations where id='summary-c'")).scalar(),'原摘要')
            self.assertFalse(inspect(c).has_table('conversation_summary_jobs'))

    def setUp(self):
        source = make_url(os.environ["TEST_POSTGRES_URL"])
        self.name = "aiws_migrations_test_" + uuid4().hex[:12]
        self.admin = create_engine(source.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with self.admin.connect() as c:
            c.execute(text(f'create database "{self.name}"'))
        self.engine = create_engine(source.set(database=self.name))

    def tearDown(self):
        from app.services.workspace_artifact_delivery import _reservation_engine

        _reservation_engine(self.engine.url).dispose()
        self.engine.dispose()
        with self.admin.connect() as c:
            c.execute(text(f'drop database "{self.name}" with (force)'))
        self.admin.dispose()

    def test_open_sandbox_migration_drains_old_commands_and_moves_live_snapshots(self):
        from dataclasses import replace
        from hashlib import sha256
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from app.core import config

        upgrade_database(self.engine, target="20261203_02")
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('owner','sandbox@example.test')"))
            c.execute(text("insert into projects(id,user_id,name) values ('p','owner','工作区')"))
            c.execute(text("""insert into sandbox_sessions(id,user_id,project_id,authorization_json,last_used_at,expires_at,workspace_version)
                values ('live','owner','p','{}',now(),now()+interval '1 hour',1),
                ('ended','owner','p','{}',now(),now()-interval '1 hour',0)"""))
            data = b"draft"
            for session in ("live", "ended"):
                c.execute(text("""insert into sandbox_workspace_files(session_id,path,digest,data)
                    values (:session,'draft.md',:digest,:data)"""),
                    {"session": session, "digest": sha256(data).hexdigest(), "data": data})
            c.execute(text("""insert into sandbox_jobs(id,user_id,project_id,plugin_key,release_id,script_key,status,execution_backend,
                plan_json,lease_version) values ('old','owner','p','builtin.python','builtin','python','running','opensandbox','{}',1)"""))
        with TemporaryDirectory() as root, patch.object(config, "settings", replace(config.settings, upload_dir=root)):
            with self.assertRaisesRegex(RuntimeError, "旧沙箱命令仍在运行"):
                upgrade_database(self.engine)
            with self.engine.begin() as c:
                c.execute(text("update sandbox_jobs set status='succeeded' where id='old'"))
            upgrade_database(self.engine)
            with self.engine.connect() as c:
                key, size = c.execute(text("select storage_key,size_bytes from sandbox_workspace_files")).one()
                self.assertEqual(size, len(data))
                self.assertEqual((Path(root) / key).read_bytes(), data)
                self.assertNotIn("data", {col["name"] for col in inspect(c).get_columns("sandbox_workspace_files")})

    def test_sandbox_tool_migration_preserves_denials_and_skill_pins(self):
        import json

        from app.services.skill_catalog import SkillCatalog
        from app.services.tools.credentials import ToolCredentialResolver

        upgrade_database(self.engine, target="20261203_03")
        catalog = SkillCatalog()
        original = next(skill for skill in catalog._definitions.values() if "sandbox.execute" in skill["required_tool_keys"])
        legacy = {**original, "required_tool_keys": ["sandbox.python.execute" if key == "sandbox.execute" else key
                                                     for key in original["required_tool_keys"]]}
        legacy["manifest_digest"] = catalog._digest(legacy)
        with self.engine.begin() as conn:
            conn.execute(text("insert into users(id,email) values ('u','sandbox-migrate@example.test')"))
            conn.execute(text("insert into projects(id,user_id,name) values ('p','u','工作区')"))
            conn.execute(text("""insert into workspace_tool_settings(id,project_id,tool_key,is_enabled) values
                ('old-code','p','sandbox.python.execute',false), ('new-command','p','sandbox.execute',true),
                ('old-commit','p','sandbox.workspace.commit',false), ('new-commit','p','sandbox.workspace.preview_commit',true)"""))
            conn.execute(text("""insert into sandbox_jobs(id,user_id,project_id,plugin_key,release_id,script_key,status,execution_backend,
                plan_json,lease_version,remote_sandbox_id,remote_command_id)
                values ('job','u','p','builtin.python','builtin','python','running','opensandbox',:plan,2,'remote','command')"""),
                {"plan": json.dumps({"tool_key": "sandbox.python.execute", "code": "print(5)"})})
            values = {"skill": original["skill_key"], "digest": legacy["manifest_digest"],
                      "version": original["version"], "manifest": catalog._json(legacy)}
            conn.execute(text("""insert into skill_installation_revisions(id,user_id,skill_key,manifest_version,
                manifest_digest,manifest_json,source_kind,security_review_status,action)
                values ('revision','u',:skill,:version,:digest,:manifest,'builtin','approved','install')"""), values)
            conn.execute(text("""insert into user_skill_installations(id,user_id,skill_key,manifest_version,manifest_digest,is_enabled)
                values ('installation','u',:skill,:version,:digest,true)"""), values)
            pinned = json.dumps({"skill_snapshots": {original["skill_key"]: {"digest": legacy["manifest_digest"]}}})
            conn.execute(text("""insert into plugin_releases(id,user_id,plugin_key,version,manifest_json)
                values ('release','u','plugin','1.0',:manifest)"""), {"manifest": pinned})
        upgrade_database(self.engine)
        with sessionmaker(self.engine)() as db:
            resolver = ToolCredentialResolver(db)
            self.assertFalse(resolver.is_tool_enabled_for_workspace(project_id="p", tool_key="sandbox.execute", execution_kind="code"))
            self.assertTrue(resolver.is_tool_enabled_for_workspace(project_id="p", tool_key="sandbox.execute", execution_kind="command"))
            self.assertFalse(resolver.is_tool_enabled_for_workspace(project_id="p", tool_key="sandbox.workspace.preview_commit"))
            keys = db.scalars(text("select tool_key from workspace_tool_settings order by tool_key")).all()
            self.assertEqual(keys, ["sandbox.execute", "sandbox.workspace.preview_commit"])
            plan, remote, command = db.execute(text("select plan_json,remote_sandbox_id,remote_command_id from sandbox_jobs")).one()
            self.assertEqual((json.loads(plan), remote, command),
                             ({"tool_key": "sandbox.execute", "code": "print(5)", "kind": "code"}, "remote", "command"))
            installed = db.scalar(text("select manifest_digest from user_skill_installations"))
            stored = db.scalar(text("select manifest_json from skill_installation_revisions"))
            self.assertEqual(catalog._parse_snapshot(stored, installed), original)
            pinned = json.loads(db.scalar(text("select manifest_json from plugin_releases")))
            self.assertEqual(pinned["skill_snapshots"][original["skill_key"]]["digest"], installed)

    def test_fresh_upgrade_and_repeat_preserves_rows(self):
        upgrade_database(self.engine)
        require_current_schema(self.engine)
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('kept','migration@example.com')"))
        upgrade_database(self.engine)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select id from users where id='kept'")).scalar(), "kept")
            self.assertTrue(inspect(c).has_table("resource_leases"))

    def test_citation_column_keeps_old_messages_unreviewed(self):
        upgrade_database(self.engine, target="20261028_01")
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('u','citation-migration@example.test')"))
            c.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned) values ('c','u','test','test',false,false)"))
            c.execute(text("insert into messages(id,conversation_id,generation_id,role,content,status) values ('m','c','g','assistant','旧答案','done')"))
        upgrade_database(self.engine)
        with self.engine.connect() as c:
            row = c.execute(text("select content,status,citation_audit,mcp_resources_json from messages where id='m'")).one()
            self.assertEqual(tuple(row), ("旧答案", "done", None, None))

    def test_memory_search_upgrade_converts_valid_json_and_keeps_business_fields(self):
        import hashlib
        upgrade_database(self.engine, target="20261105_01")
        digest = hashlib.sha256("1:数据库\n项目使用PostgreSQL".encode()).hexdigest()
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('u','memory-migration@example.test')"))
            c.execute(text("insert into user_memories(id,user_id,memory_type,title,content,source,status,is_enabled,version,"
                "embedding_vector,embedding_signature,embedding_text_hash) values "
                "('m','u','fact','数据库','项目使用PostgreSQL','manual','active',true,1,'[1,0]','test',:digest)"), {"digest": digest})
        upgrade_database(self.engine)
        with self.engine.connect() as c:
            row = c.execute(text("select title,content,version,status,search_dimensions,search_embedding::text "
                                 "from user_memories where id='m'")).one()
            self.assertEqual(tuple(row), ("数据库", "项目使用PostgreSQL", 1, "active", 2, "[1,0]"))
            self.assertTrue(c.execute(text("select search_vector @@ to_tsquery('simple','数据') "
                                          "from user_memories where id='m'")).scalar())

    def test_current_legacy_is_validated_and_adopted_without_data_loss(self):
        upgrade_database(self.engine, target=FIRST_REVISION)
        with self.engine.begin() as c:
            c.execute(text("drop table alembic_version"))
            c.execute(text("insert into users(id,email) values ('kept','legacy@example.com')"))
        with self.assertRaisesRegex(RuntimeError, "adopt-legacy"):
            upgrade_database(self.engine)
        upgrade_database(self.engine, adopt_legacy=True)
        require_current_schema(self.engine)
        with self.engine.connect() as c:
            self.assertEqual(c.execute(text("select count(*) from users where id='kept'")).scalar(), 1)

    def test_memory_trigger_migration_preserves_cursor_and_round_trips(self):
        upgrade_database(self.engine, target="20261108_03")
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('u','trigger-migration@example.test')"))
            c.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned,memory_extraction_cursor) "
                           "values ('c','u','test','test',false,false,17)"))
            c.execute(text("insert into memory_extraction_jobs(id,user_id,conversation_id,idempotency_key,source_message_ids,"
                           "cursor_end,status,attempts,max_attempts,lease_version,result_count) "
                           "values ('j','u','c','old','m',17,'succeeded',1,3,1,0)"))
        upgrade_database(self.engine, target="20261111_02")
        with self.engine.connect() as c:
            self.assertEqual(tuple(c.execute(text("select memory_scan_cursor,memory_extraction_cursor,memory_trigger_state "
                                                 "from conversations where id='c'")).one()), (17, 17, None))
            self.assertEqual(tuple(c.execute(text("select trigger_action,trigger_reason,priority from memory_extraction_jobs "
                                                 "where id='j'")).one()), ("extract_now", "legacy_batch", 0))
        with self.engine.begin() as c:
            config = migration_config()
            config.attributes["connection"] = c
            command.downgrade(config, "20261108_03")
        upgrade_database(self.engine)
        require_current_schema(self.engine)

    def test_memory_trigger_evaluation_migration_creates_decision_audit(self):
        upgrade_database(self.engine, target="20261111_01")
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('u','trigger-audit@example.test')"))
            c.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned) "
                           "values ('c','u','test','test',false,false)"))
            c.execute(text("insert into messages(id,conversation_id,generation_id,role,content,status) "
                           "values ('m','c','g','user','正文不应写入审计表','done')"))
            c.execute(text("insert into memory_extraction_jobs(id,user_id,conversation_id,idempotency_key,source_message_ids,"
                           "cursor_end,status,attempts,max_attempts,lease_version,result_count) "
                           "values ('j','u','c','audit','m',1,'pending',0,3,0,0)"))
        upgrade_database(self.engine)
        with self.engine.begin() as c:
            c.execute(text("insert into memory_trigger_decisions(id,user_id,conversation_id,message_id,source_digest,"
                           "policy_version,action,reason,priority,job_id,job_created,context_json,semantic_model_called) "
                           "values ('d','u','c','m',repeat('a',64),'rules-v2','buffer','batch_fallback',0,'j',true,"
                           ":context_json,false)"), {"context_json": '{"message_chars":12}'})
        with self.engine.connect() as c:
            row = c.execute(text("select action,job_id,job_created,context_json from memory_trigger_decisions where id='d'")).one()
            self.assertEqual(tuple(row), ("buffer", "j", True, '{"message_chars":12}'))
            self.assertTrue(inspect(c).has_table("memory_trigger_decisions"))

    def test_unknown_legacy_schema_is_rejected_without_version_stamp(self):
        with self.engine.begin() as c:
            c.execute(text("create table users(id text primary key)"))
        with self.assertRaises(RuntimeError):
            upgrade_database(self.engine, adopt_legacy=True)
        with self.engine.connect() as c:
            self.assertIsNone(MigrationContext.configure(c).get_current_revision())

    def test_memory_semantic_reservation_is_user_scoped_across_two_workers(self):
        """两个会话同时进入 buffer，真正的 PG 行锁保证用户级间隔只有一个获准。"""
        from app.models.user import User
        from app.models.conversation import Conversation
        from app.models.message import Message
        from app.models.user_setting import UserSetting
        from app.services.setting_service import SettingService
        from app.repositories.setting_repo import UserSettingRepository
        from app.services.memory_candidate_runtime import MemoryExtractionJobService, MemoryCandidateWorker
        from app.models.memory_trigger_decision import MemoryTriggerDecision
        upgrade_database(self.engine)
        sessions = sessionmaker(self.engine, expire_on_commit=False)
        jobs = []
        with sessions() as db:
            user = User(email="semantic-concurrency@example.test", username="semantic")
            db.add(user)
            db.flush()
            SettingService(UserSettingRepository(db)).get_or_create_user_settings(user.id)
            setting = db.query(UserSetting).filter_by(user_id=user.id).one()
            setting.memory_auto_candidate_enabled = True
            setting.memory_semantic_trigger_enabled = True
            db.commit()
            for index in range(2):
                conv = Conversation(user_id=user.id, model_name="test")
                db.add(conv)
                db.flush()
                for seq in range(4):
                    db.add(Message(conversation_id=conv.id, role="user", sequence=seq * 2 + 1,
                                   content=f"团队会议记录 {index}-{seq}"))
                assistant = Message(conversation_id=conv.id, role="assistant", sequence=8,
                                    content="收到", status="done")
                db.add(assistant)
                db.commit()
                jobs.append(MemoryExtractionJobService(db).enqueue_after_turn(user_id=user.id,
                    conversation_id=conv.id, assistant_message_id=assistant.id).id)
        workers = [MemoryCandidateWorker(session_factory=sessions, owner=f"reservation-{index}") for index in range(2)]
        claims = [worker._claim() for worker in workers]
        self.assertEqual({claim[0] for claim in claims}, set(jobs))
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker._reserve_semantic_call, *claim) for worker, claim in zip(workers, claims)]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(sorted(results), [False, True])
        with sessions() as db:
            self.assertEqual(db.query(MemoryTriggerDecision).filter_by(semantic_model_called=True).count(), 4)

    def test_failed_constraint_rolls_back_schema_and_version(self):
        upgrade_database(self.engine, target=FIRST_REVISION)
        with self.engine.begin() as c:
            c.execute(text("insert into users(id,email) values ('u','rollback@example.com')"))
            c.execute(text("insert into conversations(id,user_id,title,model_name,is_archived,is_pinned) values ('c','u','test','test',false,false)"))
            c.execute(text("create table resource_leases(id varchar(36) primary key)"))
        with self.assertRaises(Exception):
            upgrade_database(self.engine)
        with self.engine.connect() as c:
            self.assertEqual(MigrationContext.configure(c).get_current_revision(), FIRST_REVISION)
            self.assertTrue(inspect(c).has_table("resource_leases"))
            self.assertEqual(c.execute(text("select count(*) from conversations where id='c'")).scalar(), 1)

    def test_competing_process_sessions_cannot_exceed_limit(self):
        upgrade_database(self.engine)
        service = ResourceQuotaService(sessionmaker(self.engine))
        def acquire(_):
            try:
                return service.acquire("user", "chat", 2)
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(acquire, range(8)))
        self.assertEqual(sum(isinstance(result, str) for result in results), 2)
        self.assertEqual(results.count(429), 6)
