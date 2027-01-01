"""真实 LangGraph 检查点、隔离 SQLite 和模拟模型的 Worker 交接。"""

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.models.chat_run import ChatRun
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.tools import agent_planning
from backend.tests import test_auto_agent as auto, test_chat_runs as chat


QUERY = "读取 notes.txt。"
READ = auto.plan_call("workspace.files.read", {"file_id": "f"})
FINISH = {"action": "finish"}


class PlanningRecoveryTest(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    fixture = auto.AutoAgentTest.fixture
    call = auto.AutoAgentTest.call
    run_agent = auto.AutoAgentTest.run_agent
    expire_and_claim = auto.AutoAgentTest.expire_and_claim

    def create(self, **kwargs):
        return chat.ChatRunTest.create(self, tool_run_mode="auto", **kwargs)

    def progress(self, rid):
        with self.sessions() as db:
            return json.loads(db.get(ChatRun, rid).tool_progress_json or "{}")

    async def pause(self, *before, delay="0"):
        rid, claim, store = self.fixture()

        def busy(_):
            raise chat.ChatRunTest.busy(delay)

        async def stop(_):
            raise asyncio.CancelledError

        model = auto.ScriptedModel(*before, busy)
        with patch.object(agent_planning, "asyncio", SimpleNamespace(sleep=stop, to_thread=asyncio.to_thread)):
            with self.assertRaises(asyncio.CancelledError):
                await self.run_agent(store, model, QUERY)
        receipt = self.progress(rid)["planning_retry"]
        self.assertEqual(receipt["status"], "scheduled")
        return rid, claim, model.calls[-1]

    async def test_takeover_sends_only_reserved_retry(self):
        rid, claim, request = await self.pause(READ)
        initial = self.progress(rid)
        self.assertTrue(initial["planning_retry"]["checkpoint"])
        store = self.expire_and_claim(rid)
        model = auto.ScriptedModel(FINISH)
        await self.run_agent(store, model, QUERY)
        self.assertEqual(model.calls, [request])
        self.assertEqual(store.attempts_used(), 1)
        progress = self.progress(rid)
        self.assertEqual(initial["planning_tokens"], progress["planning_tokens"])
        self.assertEqual(progress["planning_retry"], dict(status="started", round=2, lease=claim.version + 1))

    async def test_started_retry_lost_reply_is_not_sent_again(self):
        rid, _, _ = await self.pause()

        def disconnect(_):
            raise asyncio.CancelledError

        model = auto.ScriptedModel(disconnect, FINISH)
        with self.assertRaises(asyncio.CancelledError):
            await self.run_agent(self.expire_and_claim(rid), model, QUERY)
        self.assertEqual(self.progress(rid)["planning_retry"]["status"], "started")
        with self.assertRaises(ChatToolStateUnavailable):
            await self.run_agent(self.expire_and_claim(rid, "C"), model, QUERY)
        self.assertEqual(len(model.calls), 1)

    async def test_original_due_time_and_lease_are_checked(self):
        from datetime import datetime, timedelta
        from app.services import planning_recovery

        rid, _, _ = await self.pause(delay="6")
        store = self.expire_and_claim(rid)
        due = datetime.fromisoformat(self.progress(rid)["planning_retry"]["due_at"])
        model = auto.ScriptedModel(READ, FINISH)
        waits = []

        async def advance(seconds):
            waits.append(seconds)
            clock.return_value = due

        with patch.object(planning_recovery, "utcnow", return_value=due - timedelta(seconds=2)) as clock, \
                patch.object(agent_planning, "asyncio", SimpleNamespace(sleep=advance, to_thread=asyncio.to_thread)):
            await self.run_agent(store, model, QUERY)
        self.assertEqual(waits, [2])
        self.assertEqual(len(model.calls), 2)

    async def test_changed_credential_rejects_rebuilt_request(self):
        rid, _, _ = await self.pause()
        model = auto.ScriptedModel(FINISH)
        planner = auto.PlannerRuntime
        with patch.object(auto, "PlannerRuntime", lambda kind, url, key, name: planner(kind, url, "new-test-key", name)):
            with self.assertRaises(ChatToolStateUnavailable):
                await self.run_agent(self.expire_and_claim(rid), model, QUERY)
        self.assertEqual(model.calls, [])
        progress = str(self.progress(rid))
        for sensitive in ("new-test-key", "api.example.test", QUERY, "private-response"):
            self.assertNotIn(sensitive, progress)

    async def test_changed_evidence_is_not_resent(self):
        from app.models.project_file import ProjectFile
        rid, _, _ = await self.pause(READ)
        with self.sessions.begin() as db:
            db.get(ProjectFile, "f").parsed_text = "替换正文"
        model = auto.ScriptedModel(FINISH)
        with self.assertRaises(ChatToolStateUnavailable):
            await self.run_agent(self.expire_and_claim(rid), model, QUERY)
        self.assertEqual(model.calls, [])

    async def test_missing_ledger_cannot_turn_retry_into_fresh_request(self):
        rid, _, _ = await self.pause()
        with self.sessions.begin() as db:
            db.get(ChatRun, rid).tool_progress_json = "{}"
        model = auto.ScriptedModel(FINISH)
        with self.assertRaises(ChatToolStateUnavailable):
            await self.run_agent(self.expire_and_claim(rid), model, QUERY)
        self.assertFalse(model.calls)

    async def test_interrupted_format_repair_is_not_recreated(self):
        rid, _, _ = await self.pause("bad")
        model = auto.ScriptedModel(FINISH)
        with self.assertRaises(ChatToolStateUnavailable):
            await self.run_agent(self.expire_and_claim(rid), model, QUERY)
        self.assertFalse(model.calls)

    async def test_verified_read_recovers_fourth_worker_but_only_once(self):
        from app.services.chat_tool_runtime import ChatToolPersistence
        rid, claim, _ = self.fixture()
        deadline = claim.deadline_at
        for owner in ("B", "C"):
            self.assertTrue(self.call("interrupt", claim))
            claim = self.call("claim_next", owner)
        store = ChatToolPersistence(self.sessions, claim)
        store.verify()

        def stop(_):
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await self.run_agent(store, auto.ScriptedModel(READ, stop), QUERY)
        claim = self.expire_and_claim(rid, "D").claim
        self.assertEqual(claim.version, 4)
        self.assertEqual(claim.deadline_at, deadline)
        for owner in ("E", "F"):
            self.assertTrue(self.call("interrupt", claim))
            claim = self.call("claim_next", owner)
        self.assertTrue(self.call("interrupt", claim))
        self.assertIsNone(self.call("claim_next", "G"))
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, rid).status, "interrupted")
        self.assertEqual(self.progress(rid)["worker_progress"]["attempt"], 3)

    async def test_stalled_limit_does_not_change_other_modes(self):
        from dataclasses import replace
        from app.services import chat_run_service
        _, claim, _ = self.fixture()
        with patch.object(chat_run_service, "settings", replace(chat_run_service.settings, chat_run_auto_stall_attempts=1)):
            self.assertTrue(self.call("interrupt", claim))
            self.assertIsNone(self.call("claim_next", "B"))
            chat.ChatRunTest.create(self, key="quick", tool_run_mode="quick_chat")
            self.assertTrue(self.call("interrupt", self.call("claim_next", "A")))
            self.assertIsNotNone(self.call("claim_next", "B"))

    async def test_bad_progress_cannot_block_other_expired_workers(self):
        from datetime import timedelta
        from app.services.runtime_lease import utcnow
        from app.services.agent_graph import agent_graph
        from sqlalchemy.exc import OperationalError

        rid, _, _ = self.fixture()
        other = self.create(key="another")
        self.assertIsNotNone(self.call("claim_next", "other"))
        with self.sessions.begin() as db:
            for key in (rid, other):
                run = db.get(ChatRun, key)
                run.tool_progress_json = json.dumps({"read_attempts": {"1:call:f": 1}})
                run.lease_expires_at = utcnow() - timedelta(seconds=1)
        with patch.object(agent_graph, "checkpoint_values", side_effect=OperationalError("", {}, Exception())):
            with self.assertRaises(OperationalError):
                self.call("reconcile")
        with patch.object(agent_graph, "checkpoint_values", side_effect=[ValueError(), {"checkpoint_schema": -1}]):
            self.assertEqual(self.call("reconcile"), 2)
        for key in (rid, other):
            self.assertNotIn("worker_progress", self.progress(key))

    async def test_legacy_pending_marker_alone_is_not_authorization(self):
        rid, _, _ = await self.pause()
        progress = self.progress(rid)
        progress.pop("planning_retry")
        with self.sessions.begin() as db:
            db.get(ChatRun, rid).tool_progress_json = json.dumps(progress)
        model = auto.ScriptedModel(FINISH)
        with self.assertRaises(ChatToolStateUnavailable):
            await self.run_agent(self.expire_and_claim(rid), model, QUERY)
        self.assertFalse(model.calls)

    async def test_cancellation_while_replacement_waits_for_due_time(self):
        from app.services.chat_run_service import ChatLeaseLost
        rid, _, _ = await self.pause(delay="5")
        store = self.expire_and_claim(rid)
        model = auto.ScriptedModel(FINISH)

        async def cancel(seconds):
            self.assertGreater(seconds, 0)
            with self.sessions.begin() as db:
                db.get(ChatRun, rid).status = "cancel_requested"

        with patch.object(agent_planning, "asyncio", SimpleNamespace(sleep=cancel, to_thread=asyncio.to_thread)):
            with self.assertRaises(ChatLeaseLost):
                await self.run_agent(store, model, QUERY)
        self.assertFalse(model.calls)
        self.assertEqual(self.progress(rid)["planning_retry"]["status"], "scheduled")

    async def test_new_owner_cannot_claim_before_due_time(self):
        rid, _, _ = await self.pause(delay="6")
        store = self.expire_and_claim(rid)
        model = auto.ScriptedModel(FINISH)

        async def early(_):
            pass

        with patch.object(agent_planning, "asyncio", SimpleNamespace(sleep=early, to_thread=asyncio.to_thread)):
            with self.assertRaises(ChatToolStateUnavailable):
                await self.run_agent(store, model, QUERY)
        self.assertFalse(model.calls)

    async def test_changed_charge_is_not_reused(self):
        rid, _, _ = await self.pause()
        progress = self.progress(rid)
        progress["planning_tokens"] -= 1
        with self.sessions.begin() as db:
            db.get(ChatRun, rid).tool_progress_json = json.dumps(progress)
        model = auto.ScriptedModel(FINISH)
        with self.assertRaises(ChatToolStateUnavailable):
            await self.run_agent(self.expire_and_claim(rid), model, QUERY)
        self.assertFalse(model.calls)

    async def assert_retry_blocked_on_takeover(self, decision, error):
        from app.services import agent_plugins as hooks
        from backend.tests.test_agent_plugins import installed

        decisions = []

        def restrict(event, value):
            if event.stage != "plan_retry":
                return value
            decisions.append(value)
            return value if len(decisions) == 1 else decision

        with installed(hooks.AgentPlugin("sample", "1.2", restrict=restrict)):
            with hooks.run_scope(resumed=False):
                rid, _, _ = await self.pause()
            before = self.progress(rid)
            self.assertEqual(decisions, [True])
            model = auto.ScriptedModel(FINISH)
            store = self.expire_and_claim(rid)
            with hooks.run_scope(resumed=True), self.assertRaises(error):
                await self.run_agent(store, model, QUERY)
        self.assertEqual(decisions, [True, True])
        self.assertEqual(model.calls, [])
        after = self.progress(rid)
        self.assertEqual(after["planning_tokens"], before["planning_tokens"])
        self.assertEqual(after["planning_retry"], before["planning_retry"])

    async def test_retry_veto_on_takeover(self):
        await self.assert_retry_blocked_on_takeover(False, ChatToolStateUnavailable)

    async def test_invalid_retry_policy_on_takeover(self):
        from app.services.agent_plugins import AgentPolicyError
        # 1 与 True 在普通相等比较中相同，但策略必须返回布尔值。
        await self.assert_retry_blocked_on_takeover(1, AgentPolicyError)
