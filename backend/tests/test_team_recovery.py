"""参考 DSH 团队持久化与中断恢复测试。脚本化模型，真实 Worker、文件读取与租约交接。"""

import asyncio
from dataclasses import replace
from datetime import timedelta
import os
import unittest
from unittest.mock import patch

from app.models.chat_run import ChatRun
from app.services import agent_plugins, chat_run_service
from app.services.agent_team.board import unseal
from app.services.agent_team.member import Member
from app.services.chat_run_service import ChatLeaseLost, ChatRunService
from app.services.chat_run_worker import ChatRunWorker
from app.services.runtime_lease import utcnow
from app.services.tools.executor import ToolExecutor
from backend.tests import test_team_exchange as exchange, test_workspace_schedules as fixtures
from backend.tests.test_agent_plugins import installed
from backend.tests.test_agent_team import delegate, team


class Recovery(exchange.WorkerFixture):
    def worker(self, expected):
        with patch("app.services.tools.planner.ChatProviderService", return_value=self):
            worker = ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: self)
            self.assertTrue(asyncio.run(worker.run_once()))
        with self.sessions() as db:
            run = db.get(ChatRun, self.rid)
            self.assertEqual(run.status, expected, (run.error_code, list(self.seen), self.progress().get("team")))
            return run.error_code

    def handover(self, *, unknown=False, deny=False, change_version=False):
        events, reads = [], []
        authorize, execute = Member.authorize, ToolExecutor._execute

        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team(delegate("a"))
            if name == "a" and turn == 1:
                return dict(action="call", calls=[
                    dict(id="first", tool_key="workspace.files.read", arguments=dict(file_id="selected")),
                    dict(id="second", tool_key="workspace.files.read", arguments=dict(file_id="unselected"),
                         depends_on=["first"])])
            if name == "parent" and turn == 2:
                return exchange.read("selected")
            if name == "parent" and turn == 3 and not unknown:
                return exchange.read("unselected")

        async def count(executor, call):
            reads.append(call.arguments.get("file_id"))
            return await execute(executor, call)

        async def stop(member, **kwargs):
            # 第二次读已返回但未提交时丢失租约，接管者只看得见在途意图。
            if unknown and kwargs.get("reply") and len(reads) == 2:
                raise asyncio.CancelledError()
            result = await authorize(member, **kwargs)
            if kwargs.get("reply"):
                raise asyncio.CancelledError()
            return result

        self.respond = respond
        plugin = agent_plugins.AgentPlugin("sample", "1", events.append)
        with patch.object(ToolExecutor, "_execute", count):
            with installed(plugin), patch.object(Member, "authorize", stop):
                self.worker("queued")
                self.assertEqual(reads, ["selected"])
                if not deny and not change_version:
                    self.worker("queued")
                    self.assertEqual(reads, ["selected", "unselected"])
            if deny:
                plugin = plugin._replace(restrict=lambda e, v: frozenset() if e.stage == "tool" else v)
            if change_version:
                plugin = plugin._replace(version="2")
            with installed(plugin):
                if deny or change_version:
                    self.assertEqual(self.worker("failed"), "agent_policy_denied")
                    self.assertEqual(reads, ["selected"])
                    self.assertFalse(any(e.stage == "tool_reused" for e in events))
                    return
                self.worker("succeeded")
        stages = [e.stage for e in events if e.role == "member"]
        self.assertEqual(stages.count("tool_start"), 2)
        self.assertEqual(stages.count("tool_finish"), 2)
        self.assertEqual(stages.count("tool_reused"), 1 if unknown else 2)
        self.assertEqual([e.stage for e in events if e.stage.startswith("team_")], ["team_start", "team_finish"] * 3)
        self.assertEqual([e.status for e in events if e.stage == "team_finish"], ["cancelled", "cancelled", "completed"])
        self.assertNotIn("selected", str(events))
        progress = self.progress()
        self.assertEqual(unseal(self.rid, progress["team_receipt"])["sessions"], {})
        self.assertEqual(progress["team_budget"]["used"]["tools"], len(reads))
        row = progress["team"]["tasks"][0]
        if unknown:
            self.assertEqual(reads, ["selected", "unselected", "selected"])
            self.assertEqual((row["status"], row["reason"], row["evidence_count"]), ("failed", "interrupted", 1))
            self.assertEqual(len(self.seen["a"]), 1)
        else:
            self.assertEqual(reads, ["selected", "unselected"] * 2)
            self.assertEqual((row["status"], row["attempt"], row["evidence_count"]), ("completed", 1, 2))
            self.assertEqual(len(self.seen["a"]), 2)
            for key in ("body-selected", "body-unselected"):
                self.assertIn(key, str(self.seen["a"][1]))
                self.assertNotIn(key, str(progress))

    def test_expired_lease_reports_interruption_and_reuses_member_read(self):
        events = []
        authorize = Member.authorize

        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team(delegate("a"))
            if name == "a" and turn == 1 or name == "parent" and turn == 2:
                return exchange.read("selected")

        async def expire(member, **kwargs):
            result = await authorize(member, **kwargs)
            if kwargs.get("reply"):
                with self.sessions() as db:
                    db.get(ChatRun, self.rid).lease_expires_at = utcnow() - timedelta(seconds=1)
                    db.commit()
                    self.assertEqual(ChatRunService(db).reconcile(), 1)
                raise ChatLeaseLost()
            return result

        self.respond = respond
        with installed(agent_plugins.AgentPlugin("sample", "1", events.append)):
            with patch.object(Member, "authorize", expire):
                self.worker("queued")
            self.worker("succeeded")
        self.assertEqual([(e.stage, e.status) for e in events if e.stage in {"finish", "commit_finish"}],
                         [("commit_finish", "interrupted"), ("finish", "interrupted"),
                          ("commit_finish", "completed"), ("finish", "completed")])
        self.assertEqual(sum(e.stage == "tool_reused" for e in events), 1)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 2)

    def test_new_member_pages_recover_fourth_worker(self):
        from app.models.project_file import ProjectFile

        files = ["selected", "unselected", "third"]
        with self.sessions.begin() as db:
            db.add(ProjectFile(id="third", user_id="owner", project_id="p", kind="text", storage_key="test",
                               file_name="third.txt", parsed_text="body-third"))

        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team(delegate("a"))
            if name == "a" and turn == 1:
                return dict(action="call", calls=[
                    dict(id=f"r{i}", tool_key="workspace.files.read", arguments=dict(file_id=key),
                         depends_on=[f"r{i-1}"] if i else []) for i, key in enumerate(files)])
            if name == "parent" and 2 <= turn <= 4:
                return exchange.read(files[turn - 2])

        self.respond = respond
        deadlines = []
        with patch.object(Member, "authorize", self.stop_after_read()):
            for attempt in range(1, 4):
                self.worker("queued")
                progress = self.progress()
                ledger = unseal(self.rid, progress["team_worker_progress"])
                self.assertEqual((ledger["attempt"], len(ledger["pages"])), (attempt, attempt))
                self.assertEqual(progress["team_budget"]["used"]["tools"], attempt)
                self.assertNotIn("selected", str(progress))
                with self.sessions() as db:
                    deadlines.append(db.get(ChatRun, self.rid).deadline_at)
        self.worker("succeeded")
        self.assertEqual(len(set(deadlines)), 1)
        self.assertEqual(len(self.seen["a"]), 2)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 6)

    @staticmethod
    def stop_after_read():
        authorize = Member.authorize

        async def stop(member, **kwargs):
            result = await authorize(member, **kwargs)
            if kwargs.get("reply"):
                raise ChatLeaseLost()
            return result
        return stop

    def test_reassignment_reading_covered_page_does_not_reset_stalls(self):
        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"))
                if turn == 2:
                    return team(dict(op="reassign", id="a", member="b", goal="重新核查工作区"),
                                version=body["team"]["version"])
            elif turn == 1:
                return exchange.read("selected")

        self.respond = respond
        settings = replace(chat_run_service.settings, chat_run_auto_stall_attempts=1)
        with patch.object(chat_run_service, "settings", settings), patch.object(Member, "authorize", self.stop_after_read()):
            self.worker("queued")
            self.worker("interrupted")
        progress = self.progress()
        self.assertEqual(progress["team_budget"]["used"]["tools"], 2)
        self.assertEqual(unseal(self.rid, progress["team_worker_progress"])["attempt"], 1)

    def test_concurrent_member_reads_of_one_page_only_record_one_range(self):
        async def respond(name, turn, body):
            if name == "parent":
                return team(delegate("a"), delegate("b"))
            return exchange.read("selected")

        authorize = Member.authorize
        saved = set()

        async def interrupt(member, **kwargs):
            result = await authorize(member, **kwargs)
            if kwargs.get("reply"):
                saved.add(member.task_id)
                if len(saved) == 1:
                    await asyncio.wait_for(asyncio.Event().wait(), timeout=5)
                raise ChatLeaseLost()
            return result

        self.respond = respond
        with patch.object(Member, "authorize", interrupt):
            self.worker("queued")
        progress = self.progress()
        self.assertEqual(progress["team_budget"]["used"]["tools"], 2)
        self.assertEqual(len(unseal(self.rid, progress["team_worker_progress"])["pages"]), 1)

    def test_revoked_member_read_does_not_reset_stalls(self):
        from app.models.tool_config import WorkspaceToolSetting

        async def respond(name, turn, body):
            return team(delegate("a")) if name == "parent" else exchange.read("selected")

        authorize = Member.authorize

        async def revoke(member, **kwargs):
            result = await authorize(member, **kwargs)
            if kwargs.get("reply"):
                with self.sessions.begin() as db:
                    db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
                raise ChatLeaseLost()
            return result

        self.respond = respond
        settings = replace(chat_run_service.settings, chat_run_auto_stall_attempts=1)
        with patch.object(chat_run_service, "settings", settings), patch.object(Member, "authorize", revoke):
            self.worker("interrupted")
        self.assertNotIn("team_worker_progress", self.progress())

    def test_two_handovers_keep_closed_calls(self):
        self.handover()

    def test_second_handover_preserves_partial_reads_without_retrying_unknown(self):
        self.handover(unknown=True)

    def test_same_version_can_veto_replay(self):
        self.handover(deny=True)

    def test_new_version_cannot_consume_reply(self):
        self.handover(change_version=True)

    def test_explicit_repair_after_ancestor_changed(self):
        async def respond(name, turn, body):
            if name == "parent":
                board = body["team"]
                if turn == 1:
                    return team(delegate("a"), delegate("b", depends_on=["a"]), delegate("c", depends_on=["b"]))
                if turn == 2:
                    return team(dict(op="reassign", id="a", member="d", goal="请重新核实工作区文件"), version=board["version"])
                if turn == 3:
                    return dict(action="finish")
                if turn == 4:
                    return board["repair_option"]
                if turn in (5, 6):
                    return exchange.read("selected" if turn == 5 else "unselected")
            elif turn % 2:
                return exchange.read("selected" if name == "a" or name in {"b", "c"} and turn == 1 else "unselected")

        board = self.exercise(respond)
        stale = self.seen["parent"][2]["team"]["tasks"]
        self.assertEqual([(t["status"], t["reason"]) for t in stale],
                         [("completed", ""), ("failed", "dependency_changed"), ("failed", "dependency_changed")])
        self.assertFalse(stale[1]["locators"])
        offer = self.seen["parent"][2]["team"]["repair_option"]
        self.assertEqual(offer["version"], self.seen["parent"][2]["team"]["version"])
        self.assertEqual([(task["id"], task["op"]) for task in offer["tasks"]], [("b", "continue"), ("c", "continue")])
        correction = self.seen["parent"][3]
        self.assertEqual(correction["team"]["repair_option"], offer)
        self.assertIn(f"team.version={offer['version']}", correction["replan_hint"])
        self.assertIn("b, c", correction["replan_hint"])
        self.assertIn("team.repair_option", correction["replan_hint"])
        self.assertNotIn("file_goal_hint", correction)
        self.assertNotIn("repair_option", self.seen["parent"][4]["team"])
        self.assertEqual([t["attempt"] for t in board["tasks"]], [2, 2, 2])
        self.assertEqual([t["status"] for t in board["tasks"]], ["completed"] * 3)
        self.assertEqual([len(self.seen[name]) for name in "abcd"], [2, 4, 4, 2])
        self.assertEqual([r["file_id"] for r in self.seen["parent"][4]["team"]["tasks"][1]["locators"]],
                         ["unselected"])
        for name in ("b", "c"):
            self.assertEqual([r["file_id"] for r in self.seen[name][2]["member"]["locators"]], ["unselected"])
        self.assertIn("T1", self.seen["parent"][4]["team"]["unverified"])
        self.assertEqual(len(self.sources), 2)

    def test_cancel_during_reassignment_does_not_revive_downstream(self):
        async def respond(name, turn, body):
            if name == "parent":
                board = body["team"]
                if turn == 1:
                    return team(delegate("a"), delegate("b", depends_on=["a"]))
                if turn == 2:
                    return team(dict(op="reassign", id="a", member="c", goal="重新读取工作区文件"),
                                version=board["version"])
                if turn == 3:
                    return team(dict(op="status", id="b"), version=board["version"])
                if turn == 4:
                    return exchange.read("selected")
            elif name == "c":
                board = self.progress()["team"]
                path = f"/chat/runs/{self.rid}/team/cancel"
                response = self.client.post(path, json={"task_id": "T1", "version": board["version"]})
                self.assertEqual(response.status_code, 200)
                # 取消提交后才到达的工具决策必须被挡在派发前。
                return exchange.read("unselected")
            elif turn == 1:
                return exchange.read("selected")

        board = self.exercise(respond)
        self.assertEqual([(t["status"], t["attempt"]) for t in board["tasks"]], [("cancelled", 2), ("failed", 1)])
        self.assertEqual(len(self.seen["b"]), 2)
        self.assertEqual(len(self.seen["c"]), 1)
        self.assertFalse(any("repair_option" in p["team"] for p in self.seen["parent"]))
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 3)
        self.assertFalse(any("unselected" in str(body) for body in self.seen["parent"]))

    def test_serial_team_dispatch_and_no_idle_recipient(self):
        events = []

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return exchange.read("selected")
            elif turn == 1:
                return exchange.read("selected")

        plugin = agent_plugins.AgentPlugin("sample", "1", events.append,
            lambda e, v: 1 if e.stage == "team_parallel" else v)
        with installed(plugin):
            self.exercise(respond)
        self.assertEqual([e.stage for e in events if e.stage.startswith("member_")],
                         ["member_start", "member_finish"] * 2)
        for name in ("a", "b"):
            self.assertTrue(self.seen[name])
            self.assertFalse(any(body["member"]["peers"] for body in self.seen[name]))

    def test_smaller_capacity_on_resume_cannot_reopen_waiting_slots(self):
        events = []

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return exchange.read("selected")
            elif turn == 1:
                return exchange.read("selected")

        self.respond = respond
        plugin = agent_plugins.AgentPlugin("sample", "1", events.append)
        # 先让两项进入 running，接管时只恢复一个槽。再次接管仍须遵守已落盘的较低上限。
        with patch("app.services.agent_team.runner.investigate", side_effect=asyncio.CancelledError):
            with installed(plugin):
                self.worker("queued")
                self.assertEqual([t["status"] for t in self.progress()["team"]["tasks"]], ["running"] * 2)
            with installed(plugin._replace(restrict=lambda e, v: 1 if e.stage == "team_parallel" else v)):
                self.worker("queued")
        events.clear()
        with installed(plugin):
            self.worker("succeeded")
        self.assertEqual([e.stage for e in events if e.stage.startswith("member_")],
                         ["member_start", "member_finish"] * 2)
        for name in ("a", "b"):
            self.assertTrue(self.seen[name])
            self.assertFalse(any(body["member"]["peers"] for body in self.seen[name]))

    def test_reject_before_dispatch(self):
        events = []

        async def respond(name, turn, body):
            return team(delegate("a"))

        self.respond = respond
        plugin = agent_plugins.AgentPlugin("sample", "1", events.append,
            lambda e, v: False if e.stage == "team" and e.status == "dispatch" else v)
        with installed(plugin):
            self.assertEqual(self.worker("failed"), "agent_policy_denied")
        self.assertFalse(any(e.role == "member" for e in events))
        self.assertNotIn("team", self.progress())


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需隔离 PostgreSQL")
class RecoveryPostgres(Recovery):
    database = fixtures.PostgresScheduleTests.database
