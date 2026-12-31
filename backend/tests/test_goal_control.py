"""普通 Auto 目标控制只在原任务和持久图边界生效。"""

import asyncio
from dataclasses import replace
from threading import Barrier
from datetime import timedelta
import json
import os
import unittest

from app.models.chat_run import ChatRun
from app.models.project import Project
from app.services.agent_graph.agent_graph import checkpoint_values
from app.services.chat_agent_wait import ChatAgentWait
from app.services.chat_tool_runtime import ChatToolPersistence
from app.services.runtime_lease import utcnow
from app.services.tools.run_policy import resolve_tool_run_policy
from backend.tests import test_auto_agent as auto
from backend.tests import test_chat_runs as chat
from backend.tests import test_chat_tool_recovery_postgres as pg

TASK = "请列出工作区文件，然后读取 notes.txt。"


class GoalControlTest(unittest.IsolatedAsyncioTestCase):
    setUp = chat.ChatRunTest.setUp
    tearDown = chat.ChatRunTest.tearDown
    call = chat.ChatRunTest.call
    snapshot = chat.ChatRunTest.snapshot
    client = chat.ChatRunTest.client
    events = chat.ChatRunTest.events
    fixture = auto.AutoAgentTest.fixture
    expire_and_claim = auto.AutoAgentTest.expire_and_claim
    run_agent = auto.AutoAgentTest.run_agent

    def create(self, **values):
        with self.sessions() as db:
            from app.schemas.message import ChatStreamRequest
            from app.services.chat_run_service import ChatRunService
            from app.models.user import User
            request = ChatStreamRequest(content=TASK, tool_run_mode="auto", **values)
            row = ChatRunService(db).create(user=db.get(User, "u"), request_id="goal", payload=request)
            self.url = f"/api/chat/runs/{row.id}/goal"
            return row.id

    def command(self, action, revision, *, status=200, **values):
        response = self.client().post(self.url, json={"action": action, "revision": revision, **values})
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def pause(self):
        rid, claim, store = self.fixture()
        self.assertEqual(self.command("pause", 0)["phase"], "pausing")
        with self.assertRaises(ChatAgentWait) as caught:
            await self.run_agent(store, auto.ScriptedModel(), TASK)
        self.assertTrue(self.call("park_for_tools", claim, caught.exception))
        snapshot = self.snapshot(rid)
        self.assertEqual(snapshot["goal_control"]["phase"], "paused")
        self.assertEqual(snapshot["waiting_tools"], [])
        self.assertEqual(snapshot["status"], "waiting_tool")
        self.assertEqual(store.claim.version, 1)
        self.assertIsNone(self.call("claim_next", "other"))
        return rid, snapshot["goal_control"]["revision"]

    async def test_pause_at_boundary_and_resume_preserves_evidence_budget_and_goal(self):
        rid, claim, first = self.fixture()
        policy = replace(resolve_tool_run_policy("auto"), target_planning_rounds=1)
        def pause_during_planning(request):
            self.assertEqual(self.command("pause", 0)["phase"], "pausing")
            return auto.plan_call("workspace.files.list")

        with self.assertRaises(ChatAgentWait) as caught:
            await self.run_agent(first, auto.ScriptedModel(pause_during_planning), TASK, policy=policy)
        self.assertTrue(self.call("park_for_tools", claim, caught.exception))
        with self.sessions() as db:
            saved = checkpoint_values(db, f"chat-run:{rid}")
            row = db.get(ChatRun, rid)
            self.assertIsNone(row.lease_owner)
            self.assertEqual(saved["budget"].planning_rounds_used, 1)
            self.assertEqual(saved["budget"].tool_calls_used, 1)
            self.assertEqual(json.loads(row.agent_wait_json)["refs"], [{"kind": "goal", "id": rid}])
        public = self.client().get(self.url).json()
        self.assertEqual((public["turn"], public["step"]), (1, 1))
        instruction = "优先核对审核结论"
        pending = self.command("steer", public["revision"], instruction=instruction)
        self.assertTrue(pending["pending"])
        self.command("resume", public["revision"], status=409)
        self.command("resume", pending["revision"])
        self.command("resume", pending["revision"], status=409)
        next_claim = self.call("claim_next", "B")
        self.assertEqual(claim.deadline_at, next_claim.deadline_at)
        second = ChatToolPersistence(self.sessions, next_claim)
        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}), {"action": "finish"})
        result = await self.run_agent(second, model, TASK, policy=policy)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed")
        self.assertEqual(model.requests[0]["user_guidance"], instruction)
        phase = model.requests[0]["progress"]
        self.assertEqual((phase["turn"], phase["step"]), (2, 1))
        self.assertEqual(phase["previous_turn"]["reason"], "progress_at_target")
        self.assertEqual(phase["previous_turn"]["unverified"], public["total"] - public["verified"])
        self.assertNotIn(instruction, model.calls[0]["messages"][0]["content"])
        self.assertNotIn("user_guidance", model.requests[1])
        self.assertEqual(model.requests[0]["task"], TASK)
        self.assertEqual(second.attempts_used(), 2)
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["planning_rounds_used"], 3)
        public = self.client().get(self.url).json()
        self.assertEqual((public["turn"], public["step"], public["phase"]), (2, 2, "closed"))
        self.assertEqual(public["verified"], public["total"])
        self.assertFalse(public["pending"])
        self.command("pause", public["revision"], status=409)
        events = [event for event in self.events(rid) if event["type"] == "goal_control"]
        self.assertNotIn(instruction, str(events))
        self.assertEqual(events[-1]["goal_control"], public)

    async def test_second_pause_loses_lease_before_parking_and_cannot_reuse_previous_claim(self):
        rid, revision = await self.pause()
        resumed = self.command("resume", revision)
        self.command("pause", resumed["revision"])
        second = ChatToolPersistence(self.sessions, self.call("claim_next", "B"))
        with self.assertRaises(ChatAgentWait):
            await self.run_agent(second, auto.ScriptedModel(), TASK)
        # 中断已保存，但 Worker 还未将运行标为 waiting_tool。
        third = self.expire_and_claim(rid, "C")
        with self.assertRaises(ChatAgentWait) as caught:
            await self.run_agent(third, auto.ScriptedModel(), TASK)
        self.assertTrue(self.call("park_for_tools", third.claim, caught.exception))
        public = self.snapshot(rid)["goal_control"]
        self.assertEqual((public["step"], public["phase"]), (0, "paused"))
        self.command("resume", public["revision"])
        fourth = ChatToolPersistence(self.sessions, self.call("claim_next", "D"))
        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}), {"action": "finish"})
        result = await self.run_agent(fourth, model, TASK)
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["planning_rounds_used"], 2)
        self.assertEqual(fourth.attempts_used(), 1)

    async def test_pending_guidance_is_not_acknowledged_if_no_new_plan(self):
        rid, _, store = self.fixture()
        def finish(request):
            self.command("steer", 0, instruction="优先核对结论")
            return {"action": "finish"}
        await self.run_agent(store, auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}),
                                                      finish), TASK)
        control = self.snapshot(rid)["goal_control"]
        self.assertTrue(control["pending"])
        self.assertEqual(control["phase"], "closed")

    def test_guidance_is_not_public_tool_input(self):
        from app.services.tools.action_guard import ActionScope, ToolActionGuard
        from app.services.tools.catalog import ToolCatalog
        guard = ToolActionGuard(ActionScope("搜索公开资料并给出来源"))
        guard.protect_guidance(["优先核对内部代号 CedarLedger"])
        search = ToolCatalog().get("web.tavily.search")
        self.assertTrue(guard.check(search, {"query": "公开资料"}).allowed)
        self.assertEqual(guard.check(search, {"query": "cedarledger"}).reason, "outbound_goal_guidance")
        self.assertEqual(guard.check(search, {"query": "内部代号"}).reason, "outbound_goal_guidance")

    async def test_cancelled_pause_cannot_resume(self):
        rid, revision = await self.pause()
        self.call("cancel", rid, "u")
        self.command("resume", revision, status=409)
        self.assertEqual(self.snapshot(rid)["status"], "cancelled")

    async def test_deadline_still_applies_while_parked(self):
        rid, revision = await self.pause()
        with self.sessions.begin() as db:
            db.get(ChatRun, rid).deadline_at = utcnow() - timedelta(seconds=1)
        self.command("resume", revision, status=409)
        self.call("reconcile")
        self.assertEqual(self.snapshot(rid)["status"], "expired")

    async def test_revoked_workspace_access_and_cross_user_are_denied(self):
        _, revision = await self.pause()
        self.assertEqual(self.client("v").get(self.url).status_code, 404)
        with self.sessions.begin() as db:
            db.get(Project, "p").user_id = "v"
        self.command("resume", revision, status=404)
        self.assertIsNone(self.call("claim_next", "B"))

    def test_stale_requests_sensitive_guidance_and_non_auto_rejected(self):
        rid, _, _ = self.fixture()
        for value in ["密码是私人信息", "联系 13800001234", "test@example.com", "https://example.test"]:
            self.command("steer", 0, status=422, instruction=value)
        self.command("steer", 0, instruction="优先核对日期")
        self.command("pause", 0, status=409)
        self.command("steer", 1, instruction="覆盖旧请求", status=409)
        with self.sessions.begin() as db:
            row = db.get(ChatRun, rid)
            row.request_json = json.dumps({"payload": {"tool_run_mode": "quick_chat"}})
        self.assertEqual(self.client().get(self.url).status_code, 404)
        self.assertNotIn("goal_control", self.snapshot(rid))

    def test_approval_wait_is_never_resumed_by_goal_control(self):
        rid, claim, _ = self.fixture()
        with self.sessions.begin() as db:
            row = db.get(ChatRun, rid)
            row.status = "waiting_tool"
            row.agent_wait_json = json.dumps({"refs": [{"kind": "approval", "id": "A"}]})
        self.command("resume", 0, status=409)
        self.command("pause", 0, status=409)
        self.assertEqual(self.snapshot(rid)["status"], "waiting_tool")

@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要真实 PG 隔离数据库")
class PostgresGoalControlTest(GoalControlTest):
    setUpClass = classmethod(pg.ChatToolRecoveryPostgresTest.setUpClass.__func__)
    tearDownClass = classmethod(pg.ChatToolRecoveryPostgresTest.tearDownClass.__func__)
    setUp = pg.ChatToolRecoveryPostgresTest.setUp
    tearDown = pg.ChatToolRecoveryPostgresTest.tearDown

    async def test_concurrent_same_revision_resumes_only_once(self):
        rid, revision = await self.pause()
        barrier = Barrier(2)
        def resume():
            with self.client() as client:
                barrier.wait(timeout=10)
                return client.post(self.url, json={"action": "resume", "revision": revision}).status_code

        codes = await asyncio.gather(asyncio.to_thread(resume), asyncio.to_thread(resume))
        self.assertEqual(sorted(codes), [200, 409])
        self.assertEqual(sum(e.get("reason") == "goal_resumed" for e in self.events(rid)), 1)
        self.assertIsNotNone(self.call("claim_next", "B"))
        self.assertIsNone(self.call("claim_next", "C"))
