"""任务中心跨账号、项目、来源重名与游标分页。真实 PG 测试在外层回滚事务中执行。"""

from datetime import timedelta
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.api.resource_limits import chat_subscription_capacity
from app.api.routes import agent_runtime, artifacts, chat_runs, document_tasks, personal, workspace_runs
from app.core.database import Base
from app.core.migrations import upgrade_database
from app.models.agent_runtime import AgentApproval, AgentRun, FileRevision
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import PersonalInbox, PersonalRun, PersonalTask
from app.models.plugin import SandboxJob
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.services.agent_artifact_store import AgentArtifactStore
from app.services.artifact_delivery_service import SAVE_ACTION
from app.services.personal_tasks import now


class WorkspaceRuns(unittest.TestCase):
    postgres = False

    def setUp(self):
        binding = patch.dict(os.environ, AIWS_PERSONAL_USER_ID="u")
        binding.start()
        self.addCleanup(binding.stop)
        if self.postgres:
            engine = self.engine
        else:
            engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
            self.addCleanup(engine.dispose)
            Base.metadata.create_all(engine)
        conn = engine.connect()
        self.addCleanup(conn.close)
        if self.postgres:
            self.addCleanup(conn.begin().rollback)
        self.db = Session(conn, expire_on_commit=False)
        self.addCleanup(self.db.close)
        self.user = SimpleNamespace(id="u")
        app = FastAPI()
        for routes in (workspace_runs, agent_runtime, chat_runs, artifacts, personal, document_tasks):
            app.include_router(routes.router, prefix="/api")
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[get_current_user] = lambda: self.user
        app.dependency_overrides[chat_subscription_capacity] = lambda: None
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.stamp = now()
        self.add(User(id="u"), User(id="v"))
        self.add(Project(id="p", user_id="u", name="项目"), Project(id="q", user_id="u", name="项目"),
                 Project(id="x", user_id="v", name="其他项目"))
        self.add(Conversation(id="conversation", user_id="u", project_id="p", title="标题 token=PRIVATE", model_name="test"))
        self.add(*[Message(id=role, conversation_id="conversation", role=role, content="PRIVATE")
                   for role in ("user", "assistant")])
        chat = ChatRun(id="shared", user_id="u", conversation_id="conversation", project_id="p", user_message_id="user",
            assistant_message_id="assistant", generation_id="g", client_request_id="c", request_json="PRIVATE",
            status="succeeded", event_sequence=8, max_output_tokens=100, queued_expires_at=self.stamp, created_at=self.stamp)
        self.add(chat)
        for key, uid, project, link in [("linked", "u", "p", chat.id), ("shared", "u", "q", None),
                                      ("none", "u", None, None), ("other", "v", "x", None), ("bad", "u", "x", None)]:
            self.add(AgentRun(id=key, user_id=uid, project_id=project, chat_run_id=link, idempotency_key=key,
                     updated_at=self.stamp, input_json="PRIVATE"))
        for key, uid, run in [("shared", "u", "linked"), ("mismatch", "u", "other"), ("bad-project", "u", "bad")]:
            self.add(AgentApproval(id=key, run_id=run, step_id="step", user_id=uid, action="save",
                     arguments_hash="PRIVATE", created_at=self.stamp, expires_at=self.stamp + timedelta(minutes=15)))
        self.add(ProjectFile(id="f", project_id="q", user_id="u", file_name="report.md", storage_key="PRIVATE", kind="text"))
        self.add(FileRevision(id="revision", project_file_id="f", revision_number=1, content_hash="PRIVATE",
                              parsed_text="PRIVATE", source_run_id="shared"))
        for uid, key, project in [("u", "shared", "p"), ("v", "unbound", "x")]:
            self.add(PersonalTask(id=key, user_id=uid, title="个人审批", goal="PRIVATE", key=key, project_id=project,
                     schedule="manual", timezone="UTC", file_ids=[], urls=[], notify_feishu=False,
                     created_at=self.stamp, updated_at=self.stamp))
            self.add(PersonalRun(id=key, user_id=uid, task_id=key, status="approval", calls={"PRIVATE": "large"},
                                 pending="call", created_at=self.stamp))
            self.add(PersonalInbox(id=key, user_id=uid, task_id=key, run_id=key, title="审批", kind="approval",
                     call_id="call", status="pending", body="PRIVATE", created_at=self.stamp))
        for key, plan in [("shared", "{}"), ("preview", '{"personal":{"run_id":"shared"}}'), ("invalid", "invalid")]:
            self.add(SandboxJob(id=key, user_id="u", project_id="p", plugin_key="test", release_id="release",
                     script_key="script", plan_json=plan, created_at=self.stamp))
        store = AgentArtifactStore(self.db)
        for key, state in [("artifact", "stored"), ("blocked", "revoked")]:
            artifact = store.create(run=chat, step=SimpleNamespace(id="step", chat_run_id=chat.id), key=key,
                         artifact_type="rendered_file", content_json='{"data":"PRIVATE"}', prompt_state=state)
        approval = self.db.get(AgentApproval, "shared")
        approval.action, approval.target_id, approval.arguments_hash = SAVE_ACTION, "artifact", artifact.content_hash
        store.create(run=self.db.get(AgentRun, "linked"), step=SimpleNamespace(id="step", run_id="linked"),
                     key="tool", artifact_type="tool_result", content_json='{"data":"PRIVATE"}')
        self.db.commit()
        self.sql = []
        event.listen(conn, "before_cursor_execute", lambda _c, _cur, sql, *_: self.sql.append(sql))

    def add(self, *objects):
        self.db.add_all(objects)
        self.db.flush()

    def page(self, name="runs", **params):
        response = self.client.get("/api/workspace/" + name, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("PRIVATE", response.text)
        return response.json()

    def test_pending_only_lists_actionable_work_when_legacy_disabled(self):
        self.assertEqual({item["kind"] for item in self.page("pending")["items"]}, {"agent_approval", "sandbox_job"})
        self.assertIn("personal", {item["kind"] for item in self.page()["items"]})
        self.assertEqual(self.client.get("/api/inbox/shared").json()["status"], "pending")
        self.assertEqual(self.client.post("/api/inbox/shared/approve").status_code, 404)
        self.assertEqual(self.client.get("/api/inbox/shared").json()["status"], "pending")

    def test_equal_timestamps_and_ids_keep_all_sources(self):
        for name, count in [("runs", 4), ("pending", 2)]:
            expected = self.page(name)["items"]
            self.assertEqual(len(expected), count)
            rows = []
            cursor = {}
            for _ in range(count):
                result = self.page(name, limit=1, **cursor)
                rows.extend(result["items"])
                if not result["next_cursor"]:
                    break
                cursor = dict(cursor=result["next_cursor"])
            self.assertEqual(rows, expected)
            self.assertIsNone(result["next_cursor"])
        self.assertEqual(self.client.get("/api/workspace/runs?cursor=bad").status_code, 422)
        self.assertEqual(self.client.get("/api/workspace/pending?limit=101").status_code, 422)

    def test_project_and_reference_scope(self):
        rows = {item["kind"]: item for item in self.page(project_id="p")["items"]}
        self.assertEqual(set(rows), {"chat", "personal"})
        self.assertEqual(rows["chat"]["event_sequence"], 8)
        self.assertEqual(rows["chat"]["agent_run_id"], "linked")
        self.assertEqual(rows["chat"]["approval_ids"], ["shared"])
        self.assertEqual(set(rows["chat"]["artifact_ids"]), {"artifact", "tool"})
        self.assertEqual(rows["chat"]["downloadable_ids"], ["artifact"])
        self.assertEqual(rows["personal"]["inbox_ids"], ["shared"])
        self.assertEqual(rows["personal"]["status"], "waiting_approval")
        self.assertEqual(rows["chat"]["revision_ids"], [])
        self.assertLessEqual(len(self.sql), 8)
        for field in ("personal_runs.calls", "agent_runs.input_json", "chat_runs.content", "personal_inbox.body", "s.value,"):
            self.assertNotIn(field, " ".join(self.sql))
        self.assertEqual(self.page(project_id="q")["items"][0]["revision_ids"], ["revision"])
        self.assertEqual([row["id"] for row in self.page(project_id="none")["items"]], ["none"])
        self.assertEqual(self.page(project_id="x")["items"], [])
        pending = {row["kind"]: row for row in self.page("pending", project_id="p")["items"]}
        self.assertEqual(set(pending), {"agent_approval", "sandbox_job"})
        self.assertEqual(pending["agent_approval"]["run_kind"], "chat")
        self.assertEqual(pending["agent_approval"]["target_id"], "artifact")
        self.assertEqual(pending["agent_approval"]["agent_run_id"], "linked")
        self.assertEqual(pending["sandbox_job"]["id"], "shared")
        self.assertFalse(self.page("pending", project_id="q")["items"])

    def test_precise_lookup_and_revoked_target(self):
        for kind in ("agent", "personal", "chat"):
            exact = self.page(source=kind, run="shared")
            self.assertIsNone(exact["next_cursor"])
            self.assertEqual([row["kind"] for row in exact["items"]], [kind])
        linked, = self.page(source="agent", run="linked")["items"]
        self.assertEqual((linked["kind"], linked["id"]), ("chat", "shared"))
        self.assertFalse(self.page(source="agent", run="other")["items"])
        self.assertFalse(self.page(source="agent", run="linked", project_id="q")["items"])
        for params in (dict(run="shared"), dict(source="chat"), dict(source="unknown", run="shared")):
            self.assertEqual(self.client.get("/api/workspace/runs", params=params).status_code, 422)
        self.db.get(AgentApproval, "shared").target_id = "blocked"
        self.db.flush()
        self.assertTrue(all(row["target_id"] is None for row in self.page("pending")["items"]))

    def test_waiting_refs_and_personal_revision_are_scoped(self):
        chat = self.db.get(ChatRun, "shared")
        chat.status = "waiting_tool"
        chat.agent_wait_json = json.dumps({"refs": [{"kind": "approval", "id": "shared"},
            {"kind": "approval", "id": "mismatch"}, {"kind": "sandbox", "id": "shared"},
            {"kind": "sandbox", "id": "preview"}], "events": ["PRIVATE"]})
        self.add(ProjectFile(id="report", project_id="p", user_id="u", file_name="r.md", storage_key="PRIVATE", kind="text"))
        self.add(FileRevision(id="r", project_file_id="report", revision_number=1, content_hash="PRIVATE", parsed_text="PRIVATE"))
        self.db.get(PersonalTask, "shared").report_file_id = "report"
        self.db.get(PersonalRun, "shared").calls = {key: dict(group="studio_document", action="update_report",
            result=dict(status="ok", data=dict(file_id="report", revision_id=key))) for key in ("revision", "r")}
        self.db.flush()
        rows = {item["kind"]: item for item in self.page(project_id="p")["items"]}
        self.assertEqual(rows["chat"]["approval_ids"], ["shared"])
        self.assertEqual(rows["chat"]["sandbox_job_ids"], ["shared"])
        self.assertEqual(rows["chat"]["status"], "waiting_approval")
        self.assertEqual(rows["chat"]["raw_status"], "waiting_tool")
        self.assertEqual(rows["personal"]["revision_ids"], ["r"])

    def test_invalid_receipt_collection_cannot_hide_history(self):
        self.add(ProjectFile(id="report", project_id="p", user_id="u", file_name="r.md", storage_key="PRIVATE", kind="text"))
        self.add(FileRevision(id="r", project_file_id="report", revision_number=1, content_hash="PRIVATE", parsed_text="PRIVATE"))
        self.db.get(PersonalTask, "shared").report_file_id = "report"
        self.db.get(PersonalRun, "shared").calls = ["PRIVATE"]
        self.db.flush()
        item, = self.page(source="personal", run="shared")["items"]
        self.assertEqual(item["revision_ids"], [])
        detail = self.client.get("/api/personal-tasks/shared").json()
        self.assertEqual(detail["runs"][0]["receipts"], [])

    def test_hidden_mixed_project_thread_is_not_a_task_or_pending(self):
        self.db.get(PersonalTask, "shared").thread_id = "thread"
        self.db.flush()
        self.assertTrue(self.page(source="personal", run="shared")["items"])
        self.add(PersonalTask(id="mixed", user_id="u", title="混合", goal="PRIVATE", key="mixed", project_id="q",
            thread_id="thread", schedule="manual", timezone="UTC", file_ids=[], urls=[], notify_feishu=False,
            created_at=self.stamp, updated_at=self.stamp))
        self.assertFalse(self.page(source="personal", run="shared")["items"])
        for name in ("runs", "pending"):
            self.assertFalse(any(item["task_id"] for item in self.page(name, project_id="p")["items"]))

    def test_legacy_filters_apply_before_limit(self):
        for runtime, path in (("document_workflow", "/api/document-tasks"),
                              ("durable_tool_workflow", "/api/agent-runtime/tool-runs")):
            for i in range(53):
                key = f"{runtime}{i}"
                project = "p" if i >= 3 else ["q", "x", None][i]
                self.db.add(AgentRun(id=key, user_id="u", project_id=project, runtime_kind=runtime,
                    idempotency_key=key, status="succeeded", input_json='{"file_name":"report.md"}',
                    created_at=self.stamp + timedelta(seconds=i)))
            self.db.flush()
            for project, expected in [("q", [runtime + "0"]), ("x", []),
                                      ("none", [runtime + "2"] if runtime == "durable_tool_workflow" else [])]:
                result = self.client.get(path, params={"project_id": project})
                self.assertEqual(result.status_code, 200)
                self.assertEqual([item["id"] for item in result.json()], expected)
            self.assertEqual(len(self.client.get(path).json()), 50)

    def test_sensitive_titles_and_failure_reasons(self):
        self.db.get(Conversation, "conversation").title = '{"api_key":"PRIVATE"}'
        self.db.get(PersonalRun, "shared").error = "连接 https://user:PRIVATE@example.org 失败"
        self.db.get(PersonalInbox, "shared").title = "Authorization: Bearer PRIVATE"
        self.db.flush()
        self.page()
        self.page("pending")

    def test_unbound_account_and_original_routes(self):
        self.user.id = "v"
        self.assertEqual([row["id"] for row in self.page()["items"]], ["other"])
        self.assertEqual(self.page("pending"), dict(items=[], next_cursor=None))
        self.assertNotIn("personal_", " ".join(self.sql))
        for path in ["chat/runs/shared/events", "chat/runs/shared", "agent-runtime/approvals/shared",
                     "artifacts/artifact/download", "personal-tasks/shared", "inbox"]:
            self.assertEqual(self.client.get("/api/" + path).status_code, 404, path)


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要独立 PostgreSQL 数据库")
class WorkspaceRunsPostgres(WorkspaceRuns):
    postgres = True

    @classmethod
    def setUpClass(cls):
        from backend.tests.test_migrations_postgres import MigrationPostgresTest

        # TEST_POSTGRES_URL 只提供建库权限，每个用例仍在独立事务内回滚。
        database = MigrationPostgresTest()
        database.setUp()
        cls.addClassCleanup(database.tearDown)
        cls.engine = database.engine
        upgrade_database(cls.engine)
