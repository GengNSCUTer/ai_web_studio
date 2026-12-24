import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.api.routes.personal import router
from app.core.database import Base
from app.models.personal import PersonalInbox, PersonalRun, PersonalTask
from app.models.user import User
from app.models.project import Project
from app.services.personal_bridge import PREFIX, reply
from app.services.personal_tasks import now, occurrence, schedule_due, utc
from app.services.personal_worker import claim, complete, delivered, delivery


class PersonalTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, AIWS_PERSONAL_USER_ID="owner", AIWS_STUDIO_BRIDGE_TOKEN="temporary",
                         AIWS_FEISHU_OPEN_ID="self", AIWS_OPENCLAW_TOKEN="gateway-test")
        env.start()
        self.addCleanup(env.stop)
        engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[t for t in Base.metadata.sorted_tables
                                                  if t.name.startswith("personal_") or t.name in ("users", "projects")])
        self.session = sessionmaker(engine, autoflush=False, expire_on_commit=False)
        with self.session.begin() as db:
            db.add(User(id="owner"))

        def database():
            with self.session() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: User(id="owner")
        app.dependency_overrides[get_db] = database
        self.client = TestClient(app, client=("127.0.0.1", 1212))
        self.addCleanup(self.client.close)

    def new(self, **values):
        payload = dict(idempotency_key="first", title="例行检查", goal="生成周报", **values)
        result = self.client.post("/personal-tasks", json=payload)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["id"]

    def start(self, **values):
        key = self.new(**values)
        self.assertEqual(self.client.post(f"/personal-tasks/{key}/run").status_code, 200)
        with self.session.begin() as db:
            self.job = claim(db, "owner")
        return key

    def tool(self, group, action, cid, **args):
        return self.client.post("/internal/assistant/tools/" + group,
            headers={"Authorization": "Bearer temporary"},
            json=dict(session_key=PREFIX + self.job[1], call_id=cid, action=action, arguments=args))

    def test_owner_messages_and_event_pages(self):
        payload = dict(content="你好", idempotency_key="key")
        result = self.client.post("/assistant/messages", json=payload).json()
        self.assertEqual(result, self.client.post("/assistant/messages", json=payload).json())
        self.assertEqual(len(self.client.get("/assistant/messages").json()), 1)
        with self.session.begin() as db:
            job = claim(db, "owner")
            db.flush()
            complete(db, "owner", job, "先前答复")
        self.client.post("/assistant/messages", json=dict(content="继续", thread_id=result["thread_id"],
                                                           idempotency_key="next"))
        with self.session.begin() as db:
            self.assertIn("先前答复", claim(db, "owner")[-1]["prompt"])
        self.assertGreater(self.client.get("/assistant/status").json()["last_event_id"], 0)
        self.assertFalse(self.client.get("/personal-tasks").json())
        self.assertIn("id: 1", self.client.get("/assistant/events?before=2").text)
        self.assertNotIn("你好", self.client.get("/assistant/events").text)
        with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=""):
            self.assertEqual(self.client.get("/assistant/messages").status_code, 404)
            self.assertEqual(self.client.get("/assistant/status").status_code, 404)

    @patch.dict(os.environ, AIWS_LEGACY_EXECUTION="1", AIWS_OPENCLAW_URL="ws://127.0.0.1:12345")
    def test_disable_and_reenable_legacy(self):
        from app.models.personal import PersonalWorkerState
        from app.services.personal_worker import PersonalWorker

        key = self.new(notify_feishu=True)
        path = f"/personal-tasks/{key}"
        grant = dict(task_id=key, action="feishu.notify", resource_id="self", max_uses=1,
                     expires_at=(now() + timedelta(days=1)).isoformat())
        gid = self.client.post("/permission-grants", json=grant).json()["id"]
        self.assertEqual(self.client.post(path + "/run").status_code, 200)
        with self.session.begin() as db:
            run = db.scalars(select(PersonalRun)).one()
            db.add(PersonalWorkerState(user_id="owner", heartbeat=now()))
            for kind, status in [("skill", "approved"), ("approval", "pending"), ("result", "queued")]:
                db.add(PersonalInbox(id=kind, task_id=key, user_id="owner", run_id=run.id,
                       kind=kind, status=status, title="测试", body="内容", created_at=now(),
                       call_id="notify", deliver_at=now(), recipient="self"))
        self.assertTrue(self.client.get("/assistant/status").json()["gateway_configured"])
        with patch.dict(os.environ, AIWS_LEGACY_EXECUTION="0"):
            status = self.client.get("/assistant/status").json()
            self.assertTrue(status["enabled"])
            for name in ("legacy_execution", "gateway_configured", "worker_online", "feishu_configured"):
                self.assertFalse(status[name])
            self.assertEqual(self.client.get(path).status_code, 200)
            payload = dict(title="任务", goal="目标", idempotency_key="k")
            for url, body in [("/assistant/messages", dict(content="内容", idempotency_key="m")),
                              ("/personal-tasks", payload), (path + "/confirm", payload),
                              (path + "/run", None), (path + "/resume", None),
                              ("/permission-grants", grant), ("/inbox/approval/approve", None)]:
                with self.subTest(url=url):
                    self.assertEqual(self.client.post(url, json=body).status_code, 404)
            self.job = (key, run.id)
            self.assertEqual(self.tool("studio_task", "list", "call").status_code, 404)
            self.assertFalse(PersonalWorker(self.session).uid)
            with self.session.begin() as db:
                schedule_due(db, "owner", now())
                self.assertIsNone(claim(db, "owner"))
                self.assertIsNone(delivery(db, "owner"))
                self.assertEqual(db.get(PersonalInbox, "result").status, "queued")
            self.assertEqual(self.client.post("/inbox/skill/revoke").json()["status"], "revoked")
            self.assertTrue(self.client.post(f"/permission-grants/{gid}/revoke").json()["revoked_at"])
        self.assertTrue(self.client.get("/assistant/status").json()["legacy_execution"])
        with self.session.begin() as db:
            self.assertEqual(claim(db, "owner")[1], run.id)

    def test_calendar_and_missed_schedule(self):
        key = self.new(schedule="weekdays", at="09:00")
        with self.session.begin() as db:
            task = db.get(PersonalTask, key)
            task.next_run_at = datetime(2026, 1, 1, tzinfo=UTC)
            db.flush()
            stamp = datetime(2026, 12, 20, 12, tzinfo=UTC)
            schedule_due(db, "owner", stamp)
            schedule_due(db, "owner", stamp)
            run = db.scalars(select(PersonalRun)).one()
            self.assertEqual(utc(run.scheduled_at), datetime(2026, 12, 18, 1, tzinfo=UTC))
            self.assertEqual(task.next_run_at, datetime(2026, 12, 21, 1, tzinfo=UTC))
            task.timezone, task.schedule, task.at = "America/New_York", "daily", "02:30"
            self.assertEqual(occurrence(task, datetime(2026, 3, 8, tzinfo=UTC), 1),
                             datetime(2026, 3, 9, 6, 30, tzinfo=UTC))

    def test_reclaim_and_ignore_late_completion(self):
        key = self.start()
        self.assertEqual(self.new(), key)
        self.assertEqual(self.client.post(f"/personal-tasks/{key}/run").status_code, 409)
        with self.session.begin() as db:
            self.assertIsNone(claim(db, "owner"))
            db.get(PersonalRun, self.job[1]).lease_until = now() - timedelta(minutes=1)
            db.flush()
            job = claim(db, "owner")
            self.assertEqual(job[-1]["idempotency_key"], self.job[-1]["idempotency_key"])
            db.flush()
            complete(db, "owner", self.job, "过期结果")
            complete(db, "owner", job, "真实结果")
        self.assertEqual(self.client.get("/inbox").json()[0]["body"], "真实结果")

    def start_sandbox(self):
        import json
        from dataclasses import asdict
        from app.models.plugin import SandboxWorkerState
        from app.models.project import Project
        from app.services.sandbox_policy import SandboxLimits

        Base.metadata.create_all(self.session.kw["bind"])
        with self.session.begin() as db:
            db.add(Project(id="p", user_id="owner", name="审批测试"))
            db.add(SandboxWorkerState(owner="worker", status="ready", detail="opensandbox", heartbeat_at=now(),
                runtime_policy_json=json.dumps(dict(image="test", limits=asdict(SandboxLimits.configured())))))
        return self.start(project_id="p")

    def test_approval_poll_dedup_and_pause(self):
        key = self.start_sandbox()
        call = ("studio_sandbox", "run_code")
        self.assertEqual(self.tool(*call, "1", code="print(1)").json()["status"], "waiting")
        item = self.client.get("/inbox").json()[0]
        self.client.post(f"/personal-tasks/{key}/pause")
        path = "/inbox/" + item["id"] + "/approve"
        self.assertEqual(self.client.post(path).status_code, 409)
        with self.session.begin() as db:
            self.assertIsNone(claim(db, "owner"))
        self.client.post(f"/personal-tasks/{key}/resume")
        self.assertEqual(self.client.post(path).status_code, 200)
        self.assertEqual(self.client.post(path).status_code, 409)
        with patch("app.services.personal_tools.execute_tool",
                   side_effect=[reply("waiting", job_id="job"), reply(stdout="1")]) as tool:
            with self.session.begin() as db:
                self.assertIsNone(claim(db, "owner"))
                db.get(PersonalRun, self.job[1]).lease_until = None
            with self.session.begin() as db:
                job = claim(db, "owner")
                self.assertIn("stdout", job[-1]["prompt"])
            self.assertEqual(self.tool(*call, "2", code="print(1)").json()["data"]["stdout"], "1")
            self.assertEqual(tool.call_count, 2)

    def test_notification_revoked_between_retries(self):
        key = self.start(notify_feishu=True)
        grant = self.client.post("/permission-grants", json=dict(task_id=key, action="feishu.notify",
            resource_id="self", expires_at=(now() + timedelta(days=1)).isoformat(), max_uses=1)).json()
        with self.session.begin() as db:
            complete(db, "owner", self.job, "完成")
        with self.session.begin() as db:
            item, _ = delivery(db, "owner")
        with self.session.begin() as db:
            delivered(db, "owner", item, "failed")
            db.get(PersonalInbox, item).deliver_at = now()
        self.client.post(f"/permission-grants/{grant['id']}/revoke")
        with self.session.begin() as db:
            self.assertIsNone(delivery(db, "owner"))
            self.assertEqual(db.get(PersonalInbox, item).status, "blocked")
            self.assertEqual(db.get(PersonalRun, self.job[1]).status, "succeeded")

    def test_report_requires_read_receipts(self):
        with patch("app.services.personal_tools.validate_resources"):
            self.start(report_file_id="report", file_ids=["source"])
        response = self.tool("studio_document", "update_report", "1", content="草稿", expected_revision_id="old")
        self.assertEqual(response.json()["status"], "denied")
        with self.session.begin() as db:
            complete(db, "owner", self.job, "已写入")
        self.assertEqual(self.client.get("/inbox").json()[0]["kind"], "error")

    def test_skill_review_and_revoke(self):
        self.start()
        self.tool("studio_memory", "suggest_skill", "1", title="说明", instructions="先检查版本")
        path = "/inbox/" + self.client.get("/inbox").json()[0]["id"]
        self.assertEqual(self.client.post(path + "/approve").json()["status"], "approved")
        self.assertEqual(self.client.post(path + "/revoke").json()["status"], "revoked")

    def test_internal_token_separation_and_foreign_task(self):
        key = self.start()
        with patch.dict(os.environ, AIWS_OPENCLAW_TOKEN="temporary"):
            self.assertEqual(self.tool("studio_task", "list", "bad").status_code, 403)
        with self.session.begin() as db:
            db.add_all([Project(id=k, user_id="owner", name=k) for k in ("A", "B")])
            db.get(PersonalTask, key).project_id = "A"
        with patch("app.services.personal_tools.validate_resources"):
            other = self.client.post("/personal-tasks", json=dict(title="其他", goal="测试",
                project_id="B", idempotency_key="other")).json()["id"]
        self.assertEqual(self.tool("studio_task", "pause", "p", task_id=other).json()["status"], "denied")
        self.assertEqual(self.client.get("/personal-tasks/" + other).json()["status"], "active")

    def test_cancel_invalidates_pending_approval(self):
        key = self.start_sandbox()
        self.tool("studio_sandbox", "run_code", "1", code="print(1)")
        item = self.client.get("/inbox").json()[0]
        with patch("app.services.personal_gateway.abort_agent"):
            self.client.post(f"/personal-tasks/{key}/cancel")
        self.assertEqual(self.client.post("/inbox/" + item["id"] + "/approve").status_code, 409)

    def test_feishu_draft_and_notification_are_single_use(self):
        payload = dict(session_key="agent:studio:feishu:direct:self", open_id="self", message_id="m",
                       action="create", call_id="f", arguments=dict(title="草稿", goal="待确认"))
        path = "/internal/assistant/tools/studio_task"
        headers = {"Authorization": "Bearer temporary"}
        result = self.client.post(path, json=payload, headers=headers).json()
        self.assertEqual(result["data"]["status"], "draft")
        self.assertEqual(result, self.client.post(path, json=payload, headers=headers).json())
        key = result["data"]["task_id"]
        self.assertEqual(self.client.post(f"/personal-tasks/{key}/run").status_code, 409)
        self.assertEqual(self.client.post(f"/personal-tasks/{key}/confirm", json=dict(
            title="确认", goal="执行", idempotency_key=key)).json()["status"], "active")
        self.start(notify_feishu=True)
        with self.session.begin() as db:
            complete(db, "owner", self.job, "结果")
        item = next(i for i in self.client.get("/inbox").json() if i["kind"] == "approval")
        path = "/inbox/" + item["id"] + "/approve"
        self.assertEqual(self.client.post(path).status_code, 200)
        self.assertEqual(self.client.post(path).status_code, 409)
        with self.session.begin() as db:
            self.assertIsNotNone(delivery(db, "owner"))
        with self.session.begin() as db:
            self.assertIsNone(delivery(db, "owner"))

    def test_source_comparison_and_safe_receipt(self):
        key = self.start()
        content = "相同开头" * 400
        with patch("app.services.personal_tools.execute_tool", return_value=reply(content=content, coverage="complete", truncated=False)):
            self.tool("studio_project", "read_file", "read1", file_id="f")
        with self.session.begin() as db:
            complete(db, "owner", self.job, "已完成")
        self.client.post(f"/personal-tasks/{key}/run")
        with self.session.begin() as db:
            self.job = claim(db, "owner")
        with patch("app.services.personal_tools.execute_tool", return_value=reply(content=content + "追加", coverage="complete", truncated=False)):
            result = self.tool("studio_project", "read_file", "read2", file_id="f")
        self.assertFalse(result.json()["data"]["unchanged"])
        receipts = self.client.get("/personal-tasks/" + key).json()["runs"][0]["receipts"]
        self.assertFalse(receipts[0]["unchanged"])
        self.assertNotIn("追加", str(receipts))

    def test_script_grant_validates_installed_release(self):
        with self.session.begin() as db:
            db.add(Project(id="p", user_id="owner", name="脚本测试"))
        key = self.new(project_id="p")
        payload = dict(task_id=key, action="sandbox.script", resource_id="test@v1:scripts/run.py",
                       expires_at=(now() + timedelta(hours=1)).isoformat(), max_uses=2)
        with patch("app.services.sandbox_service.SandboxService") as service:
            sandbox = service.return_value
            sandbox._script.return_value = ("v2",)
            self.assertEqual(self.client.post("/permission-grants", json=payload).status_code, 422)
            sandbox.check_execution_policy.side_effect = ValueError()
            self.assertEqual(self.client.post("/permission-grants", json=payload).status_code, 422)
            self.assertEqual(self.client.get("/permission-grants").json(), [])

    def test_runtime_hides_failures(self):
        from app.services.personal_health import runtime
        with patch("app.services.personal_health._connect_postgres", side_effect=RuntimeError("private-path")):
            result = runtime()
            self.assertNotIn("private-path", str(result))
            self.assertEqual(result["personal_worker"], "unavailable")


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要独立测试数据库")
class PersonalPostgresTest(unittest.TestCase):
    def test_concurrent_claim_and_schedule(self):
        from concurrent.futures import ThreadPoolExecutor
        from uuid import uuid4
        from sqlalchemy import make_url, text
        from app.core.migrations import upgrade_database
        from app.schemas.personal import Task
        from app.services.personal_tasks import create

        url = make_url(os.environ["TEST_POSTGRES_URL"])
        name = "aiws_personal_" + uuid4().hex[:12]
        admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        self.addCleanup(admin.dispose)

        def ddl(sql):
            with admin.connect() as conn:
                conn.execute(text(sql))

        ddl(f'CREATE DATABASE "{name}"')
        self.addCleanup(ddl, f'DROP DATABASE "{name}" WITH (FORCE)')
        engine = create_engine(url.set(database=name))
        self.addCleanup(engine.dispose)
        upgrade_database(engine)
        session = sessionmaker(engine, autoflush=False)
        with session.begin() as db:
            db.add(User(id="owner"))
            db.flush()
            create(db, "owner", Task(title="补跑", goal="生成", schedule="once",
                   once_at=now() - timedelta(hours=1), idempotency_key="once"))

        def worker(_):
            with session.begin() as db:
                schedule_due(db, "owner", now())
            with session.begin() as db:
                return claim(db, "owner")

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = list(pool.map(worker, range(4)))
        self.assertEqual(sum(bool(job) for job in jobs), 1)
        with session.begin() as db:
            self.assertEqual(db.scalars(select(PersonalRun)).one().status, "running")
