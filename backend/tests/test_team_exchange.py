"""模型离线，走实际 Worker、子图和加密回执。"""

import asyncio
from collections import defaultdict
import json
import os
import unittest
from unittest.mock import patch

from app.api.routes.chat_runs import router
from app.models.chat_run import ChatRun
from app.models.message import Message
from app.models.user_setting import UserSetting
from app.services.chat_provider_service import ChatStreamEvent
from app.services.chat_run_worker import ChatRunWorker
from backend.tests import test_agent_team as unit, test_workspace_schedules as fixtures
from backend.tests.test_agent_team import delegate, team
from backend.tests.test_auto_agent import plan_call
from backend.tests.test_chat_runs import STOP


def read(file_id):
    return plan_call("workspace.files.read", {"file_id": file_id})


def relay(to):
    return dict(action="relay", to=to, attempt=1, ref=1, purpose="verify")


class WorkerFixture(fixtures.Fixture):
    database = unit.TeamGraph.database
    progress = unit.TeamGraph.progress

    def setUp(self):
        super().setUp()
        self.client.app.include_router(router)
        self.enterContext(patch.dict(os.environ, AIWS_TEAM_MODE="1"))
        self.seen = defaultdict(list)
        with self.sessions.begin() as db:
            db.add(UserSetting(user_id="owner", memory_enabled=False, default_model="test",
                               model_context_window=16384, max_tokens=1024, ollama_base_url="http://127.0.0.1:1"))
        reply = self.client.post("/chat/runs", json=dict(conversation_id="source", content="请独立核对工作区资料，汇总结果",
            client_request_id="team-exchange", tool_run_mode="auto", team_mode=True))
        self.assertEqual(reply.status_code, 202, reply.text)
        self.rid = reply.json()["id"]

    async def complete_chat(self, **kwargs):
        body = json.loads(kwargs["messages"][-1]["content"])
        if "execution" not in body:
            if "body_labels" in body:
                labels = [s["citation_label"] for s in body["evidence"] if s["source_type"] == "workspace_file_read"]
                self.assertEqual(labels, body["body_labels"])
                answer = "已核实。" + "".join(labels)
                matches = body["answer"] == answer
                result = dict(supported=matches, check=dict(expected=None, exact=False, labels=labels,
                              verdict="match" if matches else "missing"))
                if not matches:
                    result["revision"] = answer
                return json.dumps(result)
            return '{"supported":true}'
        name = body.get("member", {}).get("member", "parent")
        if name != "parent" and not body["member"]["peers"]:
            self.assertNotIn('"action":"relay"', kwargs["messages"][0]["content"])
        self.seen[name].append(body)
        decision = await self.respond(name, len(self.seen[name]), body)
        return json.dumps(decision or dict(action="finish"))

    async def stream_chat_events(self, **kwargs):
        yield ChatStreamEvent("answer_delta", "已核实。")
        yield STOP

    def exercise(self, respond):
        self.respond = respond
        with patch("app.services.tools.planner.ChatProviderService", return_value=self):
            asyncio.run(ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: self).run_once())
        with self.sessions() as db:
            run = db.get(ChatRun, self.rid)
            self.assertEqual(run.status, "succeeded", (run.error_code, list(self.seen), self.progress().get("team")))
            self.sources = json.loads(db.get(Message, run.assistant_message_id).external_sources or "[]")
        return self.progress()["team"]


class TeamWorker(WorkerFixture):
    def test_ready_dependency_fills_slot_while_other_member_runs(self):
        started, sent = asyncio.Event(), asyncio.Event()
        overlap = []

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"), delegate("c", depends_on=["a"]))
                if turn in (2, 3):
                    return read("selected" if turn == 2 else "unselected")
            elif name == "a" and turn == 1:
                return read("selected")
            elif name == "b":
                if turn == 1:
                    await asyncio.wait_for(started.wait(), 5)
                    return read("unselected")
                if turn == 2:
                    return relay("T3")
                sent.set()
            elif name == "c":
                if turn == 1:
                    overlap.extend(r["status"] for r in self.progress()["team"]["tasks"])
                    started.set()
                    await asyncio.wait_for(sent.wait(), 5)
                    return read("selected")
                if turn == 2:
                    return read(body["member"]["inbox"][0]["locator"]["file_id"])

        with patch("app.services.agent_team.runner.MAX_PARALLEL", 2):
            board = self.exercise(respond)
        self.assertEqual(overlap, ["completed", "running", "running"])
        self.assertEqual([row["status"] for row in board["tasks"]], ["completed"] * 3)
        self.assertEqual([p["id"] for p in self.seen["c"][0]["member"]["peers"]], ["T2"])
        self.assertEqual(self.seen["c"][0]["member"]["locators"][0]["file_id"], "selected")
        self.assertEqual(board["tasks"][2]["peer_read_count"], 1)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 7)

    def test_cancel_frees_member_after_exit_and_blocks_dependents(self):
        stopped, refilled = asyncio.Event(), asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"), dict(delegate("c"), member="b"),
                                delegate("d", depends_on=["b"]))
                if turn == 2:
                    return read("selected")
            elif name == "a" and turn == 1:
                await asyncio.wait_for(refilled.wait(), 5)
                return read("selected")
            elif name == "b" and turn == 1:
                board = self.progress()["team"]
                response = self.client.post(f"/chat/runs/{self.rid}/team/cancel",
                    json={"task_id": "T2", "version": board["version"]})
                self.assertEqual(response.status_code, 200)
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    stopped.set()
                    raise
                self.fail("取消没有传递")
            elif name == "b" and turn == 2:
                self.assertTrue(stopped.is_set())
                self.assertEqual(body["member"]["address"]["id"], "T3")
                self.assertFalse(body["member"]["inbox"])
                refilled.set()
                return read("selected")

        with patch("app.services.agent_team.runner.MAX_PARALLEL", 2):
            board = self.exercise(respond)
        self.assertEqual([r["status"] for r in board["tasks"]], ["completed", "cancelled", "completed", "blocked"])
        self.assertNotIn("d", self.seen)

    def test_cross_check(self):
        ready = asyncio.Barrier(2)

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn in (3, 4):
                    return read("selected" if turn == 3 else "unselected")
                return
            if turn == 1:
                return read("selected" if name == "a" else "unselected")
            if turn == 2:
                await asyncio.wait_for(ready.wait(), 5)
                return relay("T2" if name == "a" else "T1")
            if turn == 3 and not body["member"]["inbox"]:
                return plan_call("workspace.files.list")
            if body["member"]["inbox"]:
                return read(body["member"]["inbox"][0]["locator"]["file_id"])

        board = self.exercise(respond)
        self.assertNotIn("body-", str(board))
        for row in board["tasks"]:
            self.assertEqual(row.get("sent_count"), 1, board)
            self.assertEqual(row["delivered_count"], 1)
            self.assertEqual(row["peer_read_count"], 1)
            self.assertEqual(row["unconfirmed_count"], 0)
            self.assertEqual(row["evidence_count"], 2)
        for name in ("a", "b"):
            items = [m for b in self.seen[name] for m in b["member"]["inbox"]]
            self.assertEqual(len(items), 1)
            self.assertNotIn("body-", str(items))
            self.assertEqual(items[0]["sender"]["attempt"], 1)
        self.assertIn("unverified", self.seen["parent"][2]["team"])
        self.assertEqual(len(self.sources), 2)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"],
                         8 + sum(len(self.seen[n]) - 4 for n in ("a", "b")))

    def test_reply_then_read_unresolved_received_locator(self):
        waiting, sent, answered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn in (2, 3):
                    return read("selected" if turn == 2 else "unselected")
                return
            if name == "b":
                if turn == 1:
                    waiting.set()
                    await asyncio.wait_for(sent.wait(), 5)
                    return read("unselected")
                if turn == 2:
                    return relay("T1")
                if turn == 3:
                    answered.set()
                    return read(body["member"]["received"][0]["locator"]["file_id"])
                return
            if turn == 1:
                return read("selected")
            if turn == 2:
                await asyncio.wait_for(waiting.wait(), 5)
                return relay("T2")
            if turn == 3:
                sent.set()
                await asyncio.wait_for(answered.wait(), 5)

        board = self.exercise(respond)
        incoming, after, done = [b["member"] for b in self.seen["b"][1:]]
        self.assertEqual(incoming["inbox"], after["received"])
        self.assertEqual(self.seen["b"][2]["progress"]["progress_signal"], "team_locator")
        self.assertEqual(self.seen["a"][2]["progress"]["progress_signal"], "none")
        self.assertFalse(after["inbox"])
        self.assertFalse(done["received"])
        self.assertEqual(list(after["sent"][0]), ["recipient", "ref", "purpose", "delivered"])
        self.assertEqual([row["delivered_count"] for row in board["tasks"]], [1, 1])
        self.assertEqual([row["evidence_count"] for row in board["tasks"]], [1, 2])
        self.assertEqual([row["peer_read_count"] for row in board["tasks"]], [0, 1])
        self.assertEqual(len(self.sources), 2)

    def test_finish_waits_for_late_reply_and_allows_one_review(self):
        from app.services.agent_team import exchange

        planning, waiting = asyncio.Event(), asyncio.Event()
        original = exchange.wait_for_change

        async def park(events, *, timeout):
            waiting.set()
            await original(events, timeout=timeout)

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn in (2, 3):
                    return read("selected" if turn == 2 else "unselected")
                return
            if turn == 1:
                return read("selected" if name == "a" else "unselected")
            if name == "a":
                if turn == 2:
                    await asyncio.wait_for(planning.wait(), 5)
                    return relay("T2")
                if turn == 4:
                    return read(body["member"]["inbox"][0]["locator"]["file_id"])
                return
            if turn == 2:
                planning.set()
                await asyncio.wait_for(waiting.wait(), 5)
                return relay("T1")
            if turn == 4:
                return read(body["member"]["received"][0]["locator"]["file_id"])

        with patch.object(exchange, "wait_for_change", park):
            board = self.exercise(respond)
        self.assertTrue(waiting.is_set())
        self.assertEqual([len(self.seen[name]) for name in ("a", "b")], [5, 5])
        self.assertNotIn("reminder", self.seen["a"][3]["member"])
        self.assertIn("reminder", self.seen["b"][3]["member"])
        self.assertNotIn("reminder", self.seen["b"][4]["member"])
        self.assertEqual([r["peer_read_count"] for r in board["tasks"]], [1, 1])
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 8)

    def test_sender_stays_reachable_while_recipient_searches_and_reads(self):
        from app.services.agent_team import exchange

        searching, waiting = asyncio.Event(), asyncio.Event()
        original = exchange.wait_for_change

        async def park(events, *, timeout):
            waiting.set()
            await original(events, timeout=timeout)

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn in (2, 3):
                    return read("selected" if turn == 2 else "unselected")
                return
            hints = body["member"]
            if name == "a":
                if turn == 1:
                    return read("selected")
                if turn == 2:
                    await asyncio.wait_for(searching.wait(), 5)
                    return relay("T2")
                if turn == 4:
                    return read(hints["inbox"][0]["locator"]["file_id"])
                return
            if turn == 1:
                searching.set()
                await asyncio.wait_for(waiting.wait(), 5)
                return plan_call("workspace.files.search", {"query": "selected"})
            if turn == 2:
                return plan_call("workspace.files.search", {"query": "unselected"})
            if turn == 3:
                return read("unselected")
            if turn == 4:
                ref = next(item["ref"] for item in body["execution"]["observations"]
                           if item["source_type"] == "workspace_file_read")
                return dict(relay("T1"), ref=ref)
            if turn == 5:
                return read(hints["received"][0]["locator"]["file_id"])

        with patch.object(exchange, "wait_for_change", park):
            board = self.exercise(respond)
        self.assertEqual([len(self.seen[name]) for name in ("a", "b")], [5, 6])
        self.assertTrue(self.seen["b"][1]["member"]["inbox"])
        self.assertTrue(self.seen["b"][3]["member"]["peers"])
        self.assertEqual([row["peer_read_count"] for row in board["tasks"]], [1, 1])
        self.assertEqual([row["attempt"] for row in board["tasks"]], [1, 1])
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 10)

    def test_wait_ends_when_recipient_cancelled(self):
        from app.services.agent_team import exchange

        waiting = asyncio.Event()
        original = exchange.wait_for_change

        async def park(events, *, timeout):
            waiting.set()
            await original(events, timeout=timeout)

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return read("selected")
                return
            if name == "b":
                await asyncio.wait_for(waiting.wait(), 5)
                board = self.progress()["team"]
                url = f"/chat/runs/{self.rid}/team/cancel"
                response = self.client.post(url, json={"task_id": "T2", "version": board["version"]})
                if response.status_code == 409:
                    # 等候期间，调度器可能刚好提交了发件计数。只允许刷新这次已知的版本变化。
                    current = self.progress()["team"]
                    self.assertGreater(current["version"], board["version"])
                    self.assertEqual(current["tasks"][0]["unconfirmed_count"], 1)
                    self.assertEqual(current["tasks"][1]["status"], "running")
                    response = self.client.post(url, json={"task_id": "T2", "version": current["version"]})
                self.assertEqual(response.status_code, 200)
                await asyncio.sleep(10)
                self.fail("取消未唤醒等候成员")
            if turn == 1:
                return read("selected")
            if turn == 2:
                return relay("T2")

        with patch.object(exchange, "wait_for_change", park):
            board = self.exercise(respond)
        self.assertEqual([r["status"] for r in board["tasks"]], ["completed", "cancelled"])
        self.assertEqual(board["tasks"][0]["unconfirmed_count"], 1)
        self.assertEqual(len(self.seen["a"]), 3)

    def test_late_duplicate_corrected_to_read_pending_request(self):
        from app.services.agent_team import runner

        ready, closed = asyncio.Barrier(2), asyncio.Event()
        original = runner._worker

        async def worker(*args):
            result = await original(*args)
            closed.set()
            return result

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn in (2, 3):
                    return read("selected" if turn == 2 else "unselected")
                return
            if turn == 1:
                return read("selected" if name == "a" else "unselected")
            if turn == 2:
                await asyncio.wait_for(ready.wait(), 5)
                return relay("T2" if name == "a" else "T1")
            if name == "b":
                return
            if turn == 3:
                await asyncio.wait_for(closed.wait(), 5)
                return relay("T2")
            if turn == 4:
                return read(body["member"]["inbox"][0]["locator"]["file_id"])

        with patch.object(runner, "_worker", worker):
            board = self.exercise(respond)
        retry = self.seen["a"][3]
        self.assertIn("之前已向该成员发送", retry["correction"])
        self.assertIn("本次未发出", retry["correction"])
        self.assertFalse(retry["member"]["peers"])
        self.assertFalse(retry["member"]["inbox"][0]["covered"])
        self.assertEqual(board["tasks"][0]["sent_count"], 1)
        self.assertEqual(board["tasks"][0]["peer_read_count"], 1)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 7)

    def test_delivery_during_finish_gets_one_more_decision(self):
        waiting, sent = asyncio.Event(), asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return read("selected")
                return
            if name == "b":
                if turn == 1:
                    waiting.set()
                    await asyncio.wait_for(sent.wait(), 5)
                if turn == 2:
                    return read(body["member"]["inbox"][0]["locator"]["file_id"])
                return
            if turn == 1:
                return read("selected")
            if turn == 2:
                await asyncio.wait_for(waiting.wait(), 5)
                return relay("T2")
            sent.set()

        board = self.exercise(respond)
        self.assertEqual(board["tasks"][1].get("delivered_count"), 1, board)
        self.assertEqual(board["tasks"][1]["status"], "completed")
        self.assertEqual([len(item["member"]["inbox"]) for item in self.seen["b"]], [0, 1, 0])
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 4)

    def test_late_verify_can_be_reconsidered_after_closing_inbox(self):
        waiting, sent = asyncio.Event(), asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return read("selected")
                return
            if name == "b":
                if turn == 1:
                    waiting.set()
                    await asyncio.wait_for(sent.wait(), 5)
                if turn == 3:
                    return read(body["member"]["received"][0]["locator"]["file_id"])
                return
            if turn == 1:
                return read("selected")
            if turn == 2:
                await asyncio.wait_for(waiting.wait(), 5)
                return relay("T2")
            sent.set()

        board = self.exercise(respond)
        turns = [item["member"] for item in self.seen["b"]]
        self.assertEqual([len(item["inbox"]) for item in turns], [0, 1, 0, 0])
        self.assertIn("reminder", turns[2])
        self.assertNotIn("reminder", turns[3])
        self.assertEqual(board["tasks"][1]["peer_read_count"], 1)
        self.assertNotIn("pending_verifications", self.seen["parent"][1]["team"])

    def test_parent_reassigns_unread_verify_without_replaying_delivery(self):
        waiting, sent = asyncio.Event(), asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return read("selected")
                if turn == 4:
                    board = body["team"]
                    task = board["pending_verifications"][0]
                    return team(dict(op="reassign", id=task["task_id"], member="c", goal="补查核对请求"),
                                version=board["version"])
                return
            if name == "c":
                if turn == 1:
                    return read(body["member"]["rechecks"][0]["file_id"])
                return
            if name == "b":
                if turn == 1:
                    waiting.set()
                    await asyncio.wait_for(sent.wait(), 5)
                return
            if turn == 1:
                return read("selected")
            if turn == 2:
                await asyncio.wait_for(waiting.wait(), 5)
                return relay("T2")
            sent.set()

        board = self.exercise(respond)
        self.assertEqual(len(self.seen["b"]), 3)
        parent = self.seen["parent"]
        self.assertEqual(len(parent), 5)
        request = parent[1]["team"]["pending_verifications"][0]
        self.assertEqual(request["task_id"], "b")
        self.assertEqual(parent[1]["team"]["tasks"][1]["pending_verify_count"], 1)
        self.assertEqual(parent[1]["team"]["unverified"], ["T1"])
        option = parent[1]["team"]["continue_option"]
        self.assertEqual(option["version"], parent[1]["team"]["version"])
        self.assertEqual(option["tasks"][0]["id"], "b")
        self.assertNotIn("continue_option", parent[-1]["team"])
        self.assertNotIn("unverified", parent[-1]["team"])
        self.assertEqual(board["verify_history"], [dict(sender="T1", sender_attempt=1,
            recipient="T2", recipient_attempt=1, recipient_read=False)])
        with self.sessions() as db:
            from app.services.agent_team.board import public_board
            self.assertNotIn("verify_history", public_board(db.get(ChatRun, self.rid)))
        self.assertEqual(parent[-1]["team"]["tasks"][1]["recheck_read_count"], 1)
        self.assertTrue(request["delivered"])
        self.assertEqual(request["recipient"], dict(id="T2", member="M2", attempt=1))
        self.assertEqual(parent[3]["team"]["pending_verifications"], [request])
        self.assertNotIn("pending_verifications", parent[-1]["team"])
        self.assertFalse(self.seen["c"][0]["member"]["inbox"])
        self.assertFalse(self.seen["c"][1]["member"]["rechecks"])
        row = board["tasks"][1]
        self.assertEqual(row["attempt"], 2)
        self.assertEqual(row["recheck_read_count"], 1)
        for key in ("peer_read_count", "delivered_count", "pending_verify_count"):
            self.assertNotIn(key, row)
        self.assertNotIn("selected", str(board))
        self.assertEqual(len(self.sources), 1)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 4)

    def test_cancel_receiving_attempt_before_confirmation(self):
        waiting = asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return read("selected")
                return
            if name == "b":
                waiting.set()
                await asyncio.sleep(10)
                self.fail("取消未生效")
            if turn == 1:
                return read("selected")
            if turn == 2:
                await asyncio.wait_for(waiting.wait(), 5)
                return relay("T2")
            board = self.progress()["team"]
            response = self.client.post(f"/chat/runs/{self.rid}/team/cancel",
                json={"task_id": "T2", "version": board["version"]})
            self.assertEqual(response.status_code, 200)

        board = self.exercise(respond)
        self.assertEqual(board["tasks"][1]["status"], "cancelled")
        self.assertEqual(board["tasks"][0]["status"], "completed")
        self.assertEqual(board["tasks"][0]["unconfirmed_count"], 1)
        self.assertEqual(len(self.seen["b"]), 1)

    def test_exhausted_tool_budget_rolls_back_message(self):
        from app.services import team_budget

        waiting = asyncio.Event()
        released = asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return read("selected")
                return
            if name == "b":
                waiting.set()
                await asyncio.wait_for(released.wait(), 5)
                return
            if turn == 1:
                return read("selected")
            await asyncio.wait_for(waiting.wait(), 5)
            with self.sessions.begin() as db:
                run = db.get(ChatRun, self.rid, with_for_update=True)
                team_budget.charge_child(run, tools=team_budget.remaining(run)["tools"])
            return relay("T2")

        from app.services.agent_team import runner
        original = runner._worker

        async def worker(*args):
            result = await original(*args)
            released.set()
            return result

        with patch.object(runner, "_worker", worker):
            board = self.exercise(respond)
        self.assertEqual(board["tasks"][0]["reason"], "budget_exhausted")
        self.assertNotIn("sent_count", board["tasks"][0])
        self.assertEqual(len(self.seen["b"]), 1)
        self.assertEqual(len(self.sources), 1)

    def test_previous_reads_survive_failed_retry_and_reassignment(self):
        async def respond(name, turn, body):
            if name == "parent":
                version = body["team"]["version"]
                if turn == 1:
                    return team(delegate("a"))
                if turn == 2:
                    return team(dict(op="continue", id="a", goal="私有补查"), version=version)
                if turn == 3:
                    return team(dict(op="reassign", id="a", member="b", file_ids=["selected"],
                                     goal="复核工作区文件"), version=version)
                if turn == 5:
                    return read("selected")
                return
            if name == "b":
                if turn == 1:
                    return read("selected")
                return
            if turn == 1:
                return read("selected")
            if turn == 3:
                return read("unselected")
            if turn > 3:
                raise RuntimeError("interrupt")

        board = self.exercise(respond)
        self.assertEqual(board["tasks"][0]["evidence_count"], 2, board)
        self.assertEqual(self.seen["parent"][2]["team"]["tasks"][0]["status"], "failed")
        self.assertIn("私有补查", str(self.seen["a"][2]))
        self.assertNotIn("私有补查", str(self.seen["b"]))
        self.assertNotIn("工作区资料a", str(self.seen["b"]))
        self.assertEqual([r["file_id"] for r in self.seen["b"][0]["member"]["locators"]], ["selected"])
        self.assertEqual(self.seen["parent"][4]["team"]["unverified"], ["T1"])
        self.assertEqual(len(self.sources), 1)


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需隔离 PostgreSQL")
class TeamWorkerPostgres(TeamWorker):
    database = fixtures.PostgresScheduleTests.database


class RelayRules(unittest.TestCase):
    def test_waiting_peers_do_not_form_cycles_or_wait_for_leads(self):
        from types import SimpleNamespace
        from app.services.agent_team import exchange

        peers = {key: exchange.Peer(dict(id=key, member=key, attempt=1)) for key in ("T1", "T2", "T3")}

        def finish(key, target, purpose):
            address = peers[target].address
            hints = dict(inbox=[], received=[], peers=[address],
                         sent=[dict(recipient=address, delivered=False, purpose=purpose)])
            return exchange.finish(SimpleNamespace(peers=peers, task_id=key, hints=hints))

        events = finish("T1", "T2", "verify")
        self.assertIsInstance(events, set)
        self.assertIsNone(finish("T2", "T1", "verify"))
        self.assertTrue(any(e.is_set() for e in events))
        self.assertIsNone(finish("T3", "T1", "lead"))


    def test_confirmed_delivery_waits_until_reply_or_close_within_budget(self):
        from time import perf_counter
        from types import SimpleNamespace
        from app.services.agent_team import exchange
        from app.services.agent_team.member import Member

        async def exercise():
            persistence = SimpleNamespace(write_lock=asyncio.Lock())
            peers = {key: exchange.Peer(dict(id=key, member=key, attempt=1)) for key in ("T1", "T2")}
            target = peers["T2"]
            hints = dict(inbox=[], received=[], peers=[target.address],
                         sent=[dict(recipient=target.address, delivered=True, purpose="verify")])
            member = Member(persistence, "T1", 1, None, hints, perf_counter() + 10, peers)
            args = dict(sources=[], decision=SimpleNamespace(action="finish"))
            with patch.object(member, "_authorize") as auth:
                with patch.object(exchange, "wait_for_change", wraps=exchange.wait_for_change) as wait:
                    await member.authorize(**args, round_cost_ms=11000)
                    wait.assert_not_awaited()
                    self.assertFalse(peers["T1"].accepting)
                    peers["T1"] = exchange.Peer(peers["T1"].address)
                    peers["T1"].replied_by.add("T2")
                    await member.authorize(**args)
                    wait.assert_not_awaited()
                    peers["T1"] = exchange.Peer(peers["T1"].address)
                    job = asyncio.create_task(member.authorize(**args, round_cost_ms=1000))
                    await asyncio.wait_for(peers["T1"].unavailable.wait(), 2)
                    self.assertFalse(job.done())
                    target.close()
                    await asyncio.wait_for(job, 2)
                    self.assertIsNone(peers["T1"].waiting)
                    self.assertLessEqual(wait.await_args.kwargs["timeout"], 9)
                    auth.assert_called_with(sources=[], settle=True)
            # 内部计时结束或外层取消均不得留下事件订阅。
            event = asyncio.Event()
            await exchange.wait_for_change({event}, timeout=0)
            job = asyncio.create_task(exchange.wait_for_change({event}, timeout=10))
            await asyncio.sleep(0)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
            self.assertEqual(asyncio.all_tasks(), {asyncio.current_task()})

        asyncio.run(exercise())

    def test_peer_read_requires_delivery_attempt_revision_and_coverage(self):
        from app.services.agent_team.board import project
        from app.services.agent_team.runner import _exchanges

        board = dict(version=1, members=["a", "b"], tasks=[dict(id=key, member=key, attempt=1, locators=[],
            status="completed", reason="", depends_on=[]) for key in ("a", "b")])
        sender, recipient = [dict(id=f"T{i}", member=f"M{i}", attempt=1) for i in (1, 2)]
        request = dict(file_id="f", revision_id="r", line_start=1, start_char=0, next_line=4, next_char=0)
        msg = dict(sender=sender, recipient=recipient, locator=request, purpose="lead", delivered=True)
        saved = dict(round=2, messages=[msg], readers={"T2": recipient}, reads={})

        def counts(*refs):
            saved["reads"]["T2"] = refs
            board["exchanges"] = list(_exchanges(saved, project(board)["tasks"]))
            return [row.get("peer_read_count", 0) for row in project(board)["tasks"]]

        self.assertEqual(counts(dict(request, next_line=3), dict(request, line_start=3)), [0, 1])
        self.assertEqual(counts(dict(request, revision_id="v2")), [0, 0])
        self.assertEqual(counts(dict(request, next_line=2), dict(request, line_start=3)), [0, 0])
        msg["delivered"] = False
        self.assertEqual(counts(request), [0, 0])
        msg["delivered"] = True
        self.assertEqual(counts(request), [0, 1])
        board["tasks"][1].update(attempt=2, member="a")
        self.assertNotIn("peer_read_count", project(board)["tasks"][1])
        self.assertEqual(counts(request), [0, 0])
        board["tasks"][1].update(attempt=1, member="b", status="failed", reason="interrupted")
        self.assertEqual(counts(request), [0, 0])


    def test_partial_sender_does_not_repeat_completed_recipients_read(self):
        from app.services.agent_team.board import project
        from app.services.agent_team.runner import _exchanges, _settle_verifications

        board = dict(version=1, members=["a", "b", "c"], tasks=[dict(id=key, member=key, attempt=1, locators=[],
            status="completed", reason="", depends_on=[]) for key in ("a", "b")])
        first, second = board["tasks"]
        first.update(status="failed", reason="partial")
        sender, recipient = [dict(id=f"T{i}", member=f"M{i}", attempt=1) for i in (1, 2)]
        ref = dict(file_id="f", revision_id="r", line_start=1, start_char=0, kind="workspace_file_read")
        msg = dict(sender=sender, recipient=recipient, locator=ref, purpose="verify", delivered=True)
        saved = dict(round=2, messages=[msg, dict(msg, purpose="lead"), dict(msg, delivered=False)],
                     readers={"T2": recipient}, reads={"T2": [ref]})
        current = project(board)["tasks"]
        board["exchanges"] = list(_exchanges(saved, current))
        _settle_verifications(board, saved, current)
        self.assertFalse(second["pending_verifications"])
        self.assertEqual(project(board)["tasks"][1]["peer_read_count"], 0)
        self.assertNotIn("verify_history", project(board))
        first.update(status="completed", reason="", member="c", attempt=2)
        self.assertEqual(project(board)["verify_history"], [dict(sender="T1", sender_attempt=1,
            recipient="T2", recipient_attempt=1, recipient_read=True)])
        self.assertNotIn("sent_count", project(board)["tasks"][0])
        original = board["exchanges"][0]
        original.pop("recipient_read")
        self.assertNotIn("verify_history", project(board))
        original["recipient_read"] = 1
        self.assertNotIn("verify_history", project(board))
        original["recipient_read"] = True
        first.update(status="failed", reason="access_denied")
        self.assertNotIn("verify_history", project(board))
        first.update(status="cancelled", reason="cancelled")
        self.assertNotIn("verify_history", project(board))
        first.update(status="completed", reason="")
        second.update(member="c")
        self.assertNotIn("verify_history", project(board))
        second.update(member="b")
        msg["recipient"] = dict(recipient, attempt=3)
        saved["messages"] = [msg]
        board["exchanges"] = list(_exchanges(saved, project(board)["tasks"]))
        _settle_verifications(board, saved, project(board)["tasks"])
        self.assertNotIn("verify_history", project(board))
        self.assertFalse(second["pending_verifications"])

    def test_recheck_survives_blocked_and_requires_new_recipient_read(self):
        from app.services.agent_team.board import project
        from app.services.agent_team.runner import _settle_verifications

        board = dict(version=1, members=["a", "b", "c"], tasks=[dict(id=key, member=key, attempt=1, locators=[],
            status="completed", reason="", depends_on=[]) for key in ("a", "b")])
        sender, recipient = [dict(id=f"T{i}", member=f"M{i}", attempt=1) for i in (1, 2)]
        ref = dict(file_id="f", revision_id="r", line_start=1, start_char=0, kind="workspace_file_read")
        msg = dict(sender=sender, recipient=recipient, locator=ref, purpose="verify", delivered=False)
        first, second = board["tasks"]
        second.update(status="failed", reason="interrupted")
        saved = dict(round=2, messages=[msg, dict(msg, purpose="lead")])
        _settle_verifications(board, saved, project(board)["tasks"])
        self.assertEqual(len(second["pending_verifications"]), 1)
        first.update(status="blocked", attempt=2)
        second.update(status="blocked", attempt=2, member="c")
        saved = dict(round=3, readers={"T2": recipient}, reads={"T2": [ref]})
        _settle_verifications(board, saved, project(board)["tasks"])
        self.assertEqual(len(second["pending_verifications"]), 1)
        second.update(status="completed", reason="")
        _settle_verifications(board, saved, project(board)["tasks"])
        self.assertEqual(len(second["pending_verifications"]), 1)
        saved["readers"]["T2"] = dict(recipient, member="M3", attempt=2)
        saved["reads"]["T2"] = [dict(ref, revision_id="other")]
        _settle_verifications(board, saved, project(board)["tasks"])
        self.assertEqual(len(second["pending_verifications"]), 1)
        saved["reads"]["T2"] = [ref]
        _settle_verifications(board, saved, project(board)["tasks"])
        self.assertFalse(second["pending_verifications"])
        public = project(board)["tasks"][1]
        self.assertEqual(public["recheck_read_count"], 1)
        self.assertNotIn("peer_read_count", public)
        self.assertNotIn("delivered_count", public)

    def test_recheck_visibility_binds_recipient_scope_and_independence(self):
        from types import SimpleNamespace
        from app.services.agent_team import exchange
        from app.services.tools.file_scope import FileScope, ToolRestriction

        sender = dict(id="T1", member="M1", attempt=1)
        recipient = dict(id="T2", member="M2", attempt=1)
        ref = dict(kind="workspace_file_read", file_id="ok", revision_id="r", line_start=1, start_char=0)
        request = dict(sender=sender, recipient=recipient, locator=ref, purpose="verify", delivered=True)

        def visible(address, allowed="ok", status="completed"):
            scope = FileScope(ToolRestriction(frozenset({allowed})), frozenset())
            peer = exchange.Peer(address, scope)
            rows = [dict(**sender, status=status), dict(**address, status="running")]
            member = SimpleNamespace(task_id=address["id"], peers={address["id"]: peer}, hints={}, rechecks=[request])
            exchange.prepare(member, rows, [request])
            if address != recipient:
                self.assertFalse(member.hints["inbox"] or member.hints["received"])
            return member.hints["rechecks"]

        new = dict(recipient, attempt=2)
        self.assertEqual(visible(new), [ref])
        self.assertFalse(visible(recipient))
        self.assertFalse(visible(dict(new, id="T3")))
        self.assertFalse(visible(dict(new, member=sender["member"])))
        self.assertFalse(visible(new, allowed="other"))
        self.assertFalse(visible(new, status="cancelled"))

    def test_only_allow_own_reads_and_distinct_active_recipients(self):
        from types import SimpleNamespace
        from app.services.agent_team import exchange
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.validation import ToolSchemaValidationError

        scope = FileScope(ToolRestriction(frozenset({"ok"})), frozenset())
        peers = {key: exchange.Peer(dict(id=key, member=key, attempt=1), scope) for key in ("T1", "T2")}
        rows = [dict(**peer.address, status="running") for peer in peers.values()]
        member = SimpleNamespace(task_id="T1", peers=peers, hints={})
        exchange.prepare(member, rows, [])
        ref = dict(kind="workspace_file_read", file_id="ok", revision_id="r", line_start=1)
        action = relay("T2")
        with self.assertRaises(ValueError):
            exchange.MemberDecision.model_validate(dict(action, sender="T2"))
        with self.assertRaises(ToolSchemaValidationError):
            exchange.validate(exchange.MemberDecision.model_validate(dict(action, focus="私有消息")))
        prior = dict(sender=peers["T2"].address, recipient=peers["T1"].address, locator=ref)
        for request, source, history in (
            (relay("T1"), ref, []), (relay("T3"), ref, []), (dict(action, attempt=2), ref, []),
            (action, None, []), (action, dict(ref, kind="workspace_file_search"), []),
            (action, dict(ref, file_id="private"), []), (action, ref, [prior]),
            (action, ref, [dict(prior, recipient=prior["sender"], sender=prior["recipient"])]),
        ):
            with self.assertRaises(ToolSchemaValidationError):
                exchange.admit(member, rows, history, exchange.MemberDecision.model_validate(request),
                               source, None, None, None)
        peers["T2"].accepting = False
        with self.assertRaises(ToolSchemaValidationError):
            exchange.admit(member, rows, [], exchange.MemberDecision.model_validate(action), ref, None, None, None)
