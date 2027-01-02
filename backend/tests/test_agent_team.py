"""隔离数据库与模型。真实执行 Auto 图、目录、授权检查和本地读取。"""

import asyncio
from collections import defaultdict
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine

from app.api.routes.chat_runs import router
from app.core.database import Base
from app.models.chat_run import ChatRun
from app.services.chat_tool_runtime import current_tool_persistence
from app.services.external_context_service import ExternalContextService
from app.services.research_scope import current_scope
from app.services.tools.planner import PlannerRuntime
from app.services.tools.run_policy import resolve_tool_run_policy
from backend.tests import test_team_budget as unit, test_workspace_schedules as fixtures
from backend.tests.test_auto_agent import plan_call


def delegate(name, **kw):
    return dict(id=name, member=name, op="delegate", goal="请核对工作区资料" + name, **kw)


def team(*tasks, version=0):
    return dict(action="team", version=version, tasks=tasks)


class TeamRules(unittest.TestCase):
    def test_refill_respects_busy_members_capacity_and_original_deadline(self):
        from app.services.agent_team.runner import _claim_ready

        rows = [dict(delegate(key), status="queued", depends_on=[]) for key in ("a", "b", "c", "d")]
        by_id = {row["id"]: row for row in rows}
        rows[0]["status"] = "cancelled"
        rows[1]["member"] = "a"
        # 取消中的任务还未退出。空位要让给其他可执行成员。
        self.assertEqual(_claim_ready(rows, by_id, [rows[0]], 2, float("inf")), [2])
        self.assertEqual(_claim_ready(rows, by_id, [rows[0], rows[2]], 2, float("inf")), [])
        self.assertEqual(_claim_ready(rows, by_id, [rows[2]], 2, 0), [])
        self.assertEqual([rows[i]["reason"] for i in (1, 3)], ["timeout", "timeout"])

    def test_candidate_limit_keeps_every_read_across_rounds(self):
        from app.services.agent_team.member import locators
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.schemas import ExternalSource

        scope = FileScope(ToolRestriction(), frozenset())
        limit = resolve_tool_run_policy("auto").max_calls_per_plan

        def source(op, index):
            return ExternalSource("workspace_file_" + op, "workspace", "", "", metadata={
                "tool_key": "workspace.files." + op, "file_id": f"f{index}", "revision_id": f"r{index}"})

        hits = [source("search", i) for i in range(limit + 1)]
        reads = [source("read", i) for i in range(limit + 1)]
        self.assertEqual(len(locators(hits, scope, candidate_limit=limit)), limit)
        refs = locators([*hits, *reads], scope, candidate_limit=limit)
        self.assertEqual([ref["file_id"] for ref in refs], [f"f{i}" for i in range(limit + 1)])


    def test_candidate_declaration_cannot_reintroduce_disallowed_required_id(self):
        from app.services.agent_team.member import intersect
        from app.services.tools.file_scope import FileScope, ToolRestriction

        parent = FileScope(ToolRestriction(frozenset({"ok", "other"})), frozenset())
        local = FileScope(ToolRestriction(), frozenset(), candidates=(("candidate", "ok"),),
                          required_ids=frozenset({"denied", "other"}))
        scope = intersect(parent, local, ["ok", "denied"])
        declared = scope.declared([dict(kind="resource", target="candidate")])
        self.assertEqual(declared.ids.allow, {"ok"})

    def test_repair_requires_every_parent_and_keeps_current_scope(self):
        from app.services.agent_team.board import TeamDecisionInput, planner_view, propose
        from app.services.tools.validation import ToolSchemaValidationError

        policy = resolve_tool_run_policy("auto")
        board = dict(version=7, tasks=[], members=list("abcd"))
        for key, parents in [("c", ["b", "d"]), ("b", ["a"]), ("a", []), ("d", [])]:
            board["tasks"].append(dict(id=key, depends_on=parents, member=key, attempt=1, locators=[],
                                       file_ids=["selected"], goal="核对原件", guidance="",
                                       status="failed" if parents else "completed",
                                       reason="dependency_changed" if parents else ""))
        c, b, a, d = board["tasks"]
        c["pending_verifications"] = [dict(sender=dict(member="M1"))]
        self.assertNotIn("repair_option", planner_view(board, limit=0))
        self.assertEqual([t["id"] for t in planner_view(board)["repair_option"]["tasks"]], ["b"])
        view = planner_view(board, limit=2)
        self.assertNotIn("continue_option", view)
        offer = view["repair_option"]
        self.assertEqual([task["id"] for task in offer["tasks"]], ["b", "c"])
        self.assertIn("member.rechecks", offer["tasks"][1]["goal"])
        decision = TeamDecisionInput.model_validate(offer)
        new = propose(board, decision, policy)
        self.assertEqual([(r["member"], r["attempt"], r["file_ids"]) for r in new["tasks"][:2]],
                         [("c", 2, ["selected"]), ("b", 2, ["selected"])])
        with self.assertRaises(ToolSchemaValidationError):
            propose(new, decision, policy)
        d.update(status="failed", reason="interrupted")
        self.assertEqual([t["id"] for t in planner_view(board, limit=2)["repair_option"]["tasks"]], ["b"])
        for reason in ("access_denied", "interrupted", "planning_failed", "cancelled"):
            a.update(status="cancelled" if reason == "cancelled" else "failed", reason=reason)
            blocked = planner_view(board, limit=2)
            self.assertNotIn("repair_option", blocked)
            self.assertNotIn("continue_option", blocked)
            self.assertEqual(b["attempt"], 1)

    def test_reject_stale_cyclic_and_cancelled_reassignment(self):
        from app.services.agent_team.board import TeamDecisionInput, propose
        from app.services.tools.validation import ToolSchemaValidationError

        policy = resolve_tool_run_policy("auto")

        def apply(board, *items, version=0):
            return propose(board, TeamDecisionInput.model_validate(json.loads(json.dumps(
                team(*items, version=version)))), policy)

        board = dict(version=0, tasks=[], members=[])
        with self.assertRaises(ToolSchemaValidationError):
            apply(board, delegate("a", depends_on=["b"]), delegate("b", depends_on=["a"]))
        self.assertFalse(board["tasks"])
        first = apply(board, delegate("a"))
        with self.assertRaises(ToolSchemaValidationError):
            apply(first, dict(op="status", id="a"))
        stopped = apply(first, dict(op="cancel", id="a"), version=1)
        with self.assertRaises(ToolSchemaValidationError):
            apply(stopped, dict(op="reassign", id="a", member="b", goal="违规继续"), version=2)


class TeamGraph(fixtures.Fixture):
    start = unit.TeamBudget.start
    submit = unit.TeamBudget.submit

    def database(self):
        root = self.enterContext(TemporaryDirectory())
        engine = create_engine(f"sqlite:///{root}/team.db", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        return engine

    def setUp(self):
        super().setUp()
        self.client.app.include_router(router)
        self.enterContext(patch.dict(os.environ, AIWS_TEAM_MODE="1"))
        self.body = dict(conversation_id="source", content="请独立核对工作区资料，汇总结果", client_request_id="team",
                         tool_run_mode="auto", team_mode=True)
        self.start()
        self.seen = defaultdict(list)
        self.loop = self.enterContext(asyncio.Runner())

    def progress(self):
        with self.sessions() as db:
            return json.loads(db.get(ChatRun, self.rid).tool_progress_json)

    async def complete_chat(self, **kwargs):
        body = json.loads(kwargs["messages"][-1]["content"])
        name = body.get("member", {}).get("member", "parent")
        self.seen[name].append(body)
        if name == "parent" and len(self.seen[name]) == 1:
            self.assertEqual(body["team"]["mode"], "user_selected_team")
            self.assertIn("优先用 action=team", body["team"]["priority"])
            instructions = kwargs["messages"][0]["content"]
            self.assertNotIn('{"action":"call"', instructions)
            self.assertEqual(instructions.count('"op":"delegate"'), 2)
        if name != "parent":
            self.assertNotIn("team", body)
            self.assertTrue(all(tool["tool_key"] in {"workspace.files.list", "workspace.files.search",
                "workspace.files.read"} for tool in body["tools"]))
        result = await self.respond(name, len(self.seen[name]), body)
        return json.dumps(result, ensure_ascii=False)

    async def invoke(self):
        token = current_tool_persistence.set(self.runtime)
        try:
            with self.sessions() as db:
                chat = db.get(ChatRun, self.rid)
                service = ExternalContextService(db=db, user_id=chat.user_id, project_id=chat.project_id,
                    assistant_message_id=chat.assistant_message_id, run_policy=resolve_tool_run_policy("auto"))
                service.executor.research_scope = current_scope(db, chat.user_id, chat.project_id, chat.assistant_message_id)
                service.planner.chat_provider = self
                service.planner.candidate_selector.semantic_retriever = None
                return await service.build_context(query=self.body["content"], enabled=True, max_chars=5000,
                    allow_external=False, planner_runtime=PlannerRuntime("openai-compatible", "https://example.test/v1",
                                                                        None, "offline", 16384))
        finally:
            current_tool_persistence.reset(token)

    def test_planning_retry_takeover(self):
        from types import SimpleNamespace
        from app.services.chat_run_service import ChatRunService
        from app.services.chat_tool_runtime import ChatToolPersistence
        from app.services.tools import agent_planning
        from backend.tests.test_chat_runs import ChatRunTest

        async def respond(name, turn, body):
            if turn == 1:
                return plan_call("workspace.files.read", {"file_id": "selected"})
            if turn == 2:
                raise ChatRunTest.busy()
            return dict(action="finish")

        async def stop(_):
            raise asyncio.CancelledError

        self.respond = respond
        with patch.object(agent_planning, "asyncio", SimpleNamespace(sleep=stop, to_thread=asyncio.to_thread)):
            with self.assertRaises(asyncio.CancelledError):
                self.loop.run(self.invoke())
        before = self.progress()
        self.assertEqual(before["team_budget"]["used"]["requests"], 3)
        self.assertEqual(before["team_budget"]["used"]["tools"], 1)
        with self.sessions() as db:
            service = ChatRunService(db)
            self.assertTrue(service.interrupt(self.runtime.claim))
            self.runtime = ChatToolPersistence(self.sessions, service.claim_next("replacement"))
        self.runtime.verify()
        result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)
        self.assertEqual(self.seen["parent"][1:], [self.seen["parent"][1]] * 2)
        self.assertEqual(before["team_budget"], self.progress()["team_budget"])

    def test_independent(self):
        async def respond(name, turn, body):
            return dict(action="finish")

        self.respond = respond
        self.loop.run(self.invoke())
        self.assertNotIn("team", self.progress())
        self.assertEqual(list(self.seen), ["parent"])

    def test_parallel_and_verify(self):
        barrier = asyncio.Barrier(2)

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a", file_ids=["selected"]), delegate("b", file_ids=["unselected"]))
                if turn == 2:
                    self.assertEqual([item["status"] for item in body["team"]["tasks"]], ["completed"] * 2, body["team"])
                    refs = [item["locators"][-1]["file_id"] for item in body["team"]["tasks"]]
                    self.assertEqual(refs, ["selected", "unselected"])
                    self.assertNotIn("body-selected", str(body))
                    return plan_call("workspace.files.read", {"file_id": refs[0]})
                return dict(action="finish")
            if turn == 1:
                await asyncio.wait_for(barrier.wait(), 4)
                return plan_call("workspace.files.list")
            if turn == 2:
                return plan_call("workspace.files.read", {"file_id": "selected" if name == "a" else "unselected"})
            return dict(action="finish")

        self.respond = respond
        result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)
        self.assertNotIn("body-unselected", result.context_text)
        self.assertEqual(len(self.seen["a"]), 3)
        self.assertEqual(len(self.seen["b"]), 3)
        progress = self.progress()
        self.assertEqual(progress["team_budget"]["used"]["tools"], 5)
        self.assertNotIn("body-", str(progress["team"]))

    def test_reassign_dependency_continue_and_parent_feedback(self):
        async def respond(name, turn, body):
            if name == "parent":
                board = body["team"]
                if turn == 1:
                    return team(delegate("a"), delegate("b", depends_on=["a"]))
                if turn == 2:
                    self.assertEqual([r["status"] for r in board["tasks"]], ["failed", "blocked"])
                    return team(dict(id="a", op="reassign", member="c", goal="核实工作区文件甲"), version=board["version"])
                if turn == 3:
                    self.assertEqual([r["status"] for r in board["tasks"]], ["completed", "completed"])
                    return team(dict(id="b", op="continue", goal="补查甲"), version=board["version"])
                if turn == 5:
                    self.assertIn("unverified", board)
                    return plan_call("workspace.files.read", {"file_id": "selected"})
                return dict(action="finish")
            if name == "a":
                raise RuntimeError("私有错误")
            if name == "b":
                self.assertTrue(body["member"]["locators"])
                if turn >= 3:
                    self.assertEqual(body["member"]["guidance"], "补查甲")
            if turn % 2:
                return plan_call("workspace.files.read", {"file_id": "selected"})
            return dict(action="finish")

        self.respond = respond
        result = self.loop.run(self.invoke())
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed")
        self.assertEqual(len(self.seen["b"]), 4)
        self.assertNotIn("私有错误", str(self.progress()))
        self.assertNotIn("补查甲", str(self.progress()))

    def test_cancel_member_while_awaiting_model(self):
        interrupted = asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"))
                self.assertEqual(body["team"]["tasks"][0]["status"], "cancelled")
                return dict(action="finish")
            board = self.progress()["team"]
            response = self.client.post(f"/chat/runs/{self.rid}/team/cancel",
                json={"task_id": "T1", "version": board["version"]})
            self.assertEqual(response.status_code, 200)
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                interrupted.set()
                raise
            self.fail("子任务取消未传递")

        self.respond = respond
        self.loop.run(self.invoke())
        self.assertTrue(interrupted.is_set())
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 0)

    def test_budget_blocks_child_and_parent_can_still_verify(self):
        from app.services import team_budget

        with self.sessions.begin() as db:
            run = self.runtime._lock(db)
            from backend.tests.test_team_budget import legacy_limits
            legacy_limits(run)
            team_budget.charge_child(run, tools=team_budget.remaining(run)["tools"])

        async def respond(name, turn, body):
            if name != "parent":
                return plan_call("workspace.files.list")
            if turn == 1:
                return team(delegate("a"))
            if turn == 2:
                self.assertEqual(body["team"]["tasks"][0]["reason"], "budget_exhausted")
                return plan_call("workspace.files.read", {"file_id": "selected"})
            return dict(action="finish")

        self.respond = respond
        result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)

    def test_child_refuses_extra_files_and_recursion(self):
        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a", file_ids=["selected"]), delegate("b"))
                self.assertEqual([r["status"] for r in body["team"]["tasks"]], ["failed"] * 2)
                return dict(action="finish")
            if name == "a":
                return plan_call("workspace.files.read", {"file_id": "unselected"})
            return team(delegate("recursive"))

        self.respond = respond
        result = self.loop.run(self.invoke())
        self.assertNotIn("recursive", self.seen)
        self.assertFalse(result.sources)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 0)

    def test_resume_completed_receipt_without_redispatch(self):
        from app.services.chat_run_service import ChatLeaseLost
        from app.services.chat_tool_runtime import ChatToolPersistence

        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team(delegate("a"))
            if name == "a" and turn == 1 or name == "parent" and turn == 2:
                return plan_call("workspace.files.read", {"file_id": "selected"})
            return dict(action="finish")

        self.respond = respond
        original = self.runtime.record_agent_progress

        def interrupt(state, stage):
            if stage == "observed":
                raise ChatLeaseLost()
            return original(state, stage)

        with patch.object(self.runtime, "record_agent_progress", interrupt), self.assertRaises(asyncio.CancelledError):
            self.loop.run(self.invoke())
        self.assertEqual(self.progress()["team"]["tasks"][0]["status"], "completed")
        self.runtime = ChatToolPersistence(self.sessions, self.runtime.claim)
        self.runtime.verify()
        result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)
        self.assertEqual(len(self.seen["a"]), 2)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 2)

    def test_revoke_before_confirmation_rejects_pending_message(self):
        from types import SimpleNamespace
        from app.models.project_file import ProjectFile
        from app.models.tool_config import WorkspaceToolSetting
        from app.services.agent_team import exchange
        from app.services.tool_invocation_runtime import InvocationRuntimeError
        from app.services.tools.catalog import ToolCatalog
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.workspace_file_provenance import current_file_provenance

        scope = FileScope(ToolRestriction(), frozenset())
        peers = {key: exchange.Peer(dict(id=key, member=key, attempt=1), scope) for key in ("T1", "T2")}
        rows = [dict(**peer.address, status="running") for peer in peers.values()]
        member = SimpleNamespace(task_id="T2", peers=peers, hints={})
        with self.sessions.begin() as db:
            ref = current_file_provenance(db=db, project_file=db.get(ProjectFile, "selected"))
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        messages = [dict(sender=peers["T1"].address, recipient=peers["T2"].address, delivered=False, purpose="lead",
            locator=dict(file_id="selected", revision_id=ref["revision_id"], kind="workspace_file_read"))]
        exchange.prepare(member, rows, messages)
        with self.sessions() as db:
            run = self.runtime._lock(db)
            catalog = ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id)
            with self.assertRaises(InvocationRuntimeError):
                exchange.verify_inbox(member, rows, messages, db, run, catalog, confirm=True)
        self.assertFalse(messages[0]["delivered"])
        rows[0]["status"] = "cancelled"
        exchange.prepare(member, rows, messages)
        self.assertFalse(member.hints["inbox"])

    def test_takeover_releases_work_without_replaying_dispatched_member(self):
        from app.services.chat_run_service import ChatLeaseLost
        from app.services.chat_tool_runtime import ChatToolPersistence

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b", depends_on=["a"]), delegate("c", depends_on=["a"]))
                if turn == 2:
                    self.assertEqual(body["team"]["work"][0]["owner"]["id"], "T3")
                    return plan_call("workspace.files.read", {"file_id": "selected"})
            if name == "a":
                if turn == 1:
                    return plan_call("workspace.files.read", {"file_id": "selected"})
                if turn == 2:
                    return dict(action="create", ref=1)
            if name == "b":
                if turn == 1:
                    return dict(action="claim", work_id="W1", revision=1)
                self.assertTrue(body["member"]["work"][0]["mine"])
                raise ChatLeaseLost()
            if name == "c":
                item = body["member"]["work"][0]
                if turn == 1:
                    self.assertTrue(item["claimable"])
                    self.assertNotIn("owner", item)
                    return dict(action="claim", work_id="W1", revision=3)
                if turn == 2:
                    return plan_call("workspace.files.read", {"file_id": item["locator"]["file_id"]})
                if turn == 3:
                    return dict(action="complete", work_id="W1", revision=4)
            return dict(action="finish")

        self.respond = respond
        with patch("app.services.agent_team.runner.MAX_PARALLEL", 1):
            with self.assertRaises(asyncio.CancelledError):
                self.loop.run(self.invoke())
            self.runtime = ChatToolPersistence(self.sessions, self.runtime.claim)
            self.runtime.verify()
            result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)
        self.assertEqual(len(self.seen["b"]), 2)
        self.assertEqual(self.progress()["team"]["tasks"][1]["reason"], "interrupted")
        self.assertEqual(self.seen["parent"][1]["team"]["work"][0]["status"], "completed")
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 7)

    def test_takeover_after_refill_only_starts_never_dispatched_tasks(self):
        from app.services.chat_run_service import ChatLeaseLost
        from app.services.chat_tool_runtime import ChatToolPersistence

        waiting = asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team(delegate("a"), delegate("b"), delegate("c", depends_on=["a"]),
                            delegate("d"), delegate("e", depends_on=["c"]))
            if name == "b":
                waiting.set()
                await asyncio.sleep(10)
                self.fail("接管前未中止旧成员")
            if name == "c":
                await asyncio.wait_for(waiting.wait(), 5)
                raise ChatLeaseLost()
            if name in {"a", "d"} and turn == 1 or name == "parent" and turn == 2:
                return plan_call("workspace.files.read", {"file_id": "selected"})
            return dict(action="finish")

        self.respond = respond
        with patch("app.services.agent_team.runner.MAX_PARALLEL", 2), self.assertRaises(asyncio.CancelledError):
            self.loop.run(self.invoke())
        rows = self.progress()["team"]["tasks"]
        self.assertEqual([r["status"] for r in rows], ["completed", "running", "running", "queued", "queued"])
        self.runtime = ChatToolPersistence(self.sessions, self.runtime.claim)
        self.runtime.verify()
        self.loop.run(self.invoke())
        rows = self.progress()["team"]["tasks"]
        self.assertEqual([r["reason"] for r in rows], ["", "interrupted", "interrupted", "", "dependency_failed"])
        self.assertEqual([len(self.seen[k]) for k in "abcde"], [2, 1, 1, 2, 0])
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 3)

    def test_interrupt_after_send_keeps_pending_receipt_and_read(self):
        from app.services.chat_run_service import ChatLeaseLost
        from app.services.chat_tool_runtime import ChatToolPersistence

        waiting = asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    return plan_call("workspace.files.read", {"file_id": "selected"})
                return dict(action="finish")
            if name == "b":
                waiting.set()
                await asyncio.sleep(10)
                self.fail("接管不得重启成员")
            if turn == 1:
                return plan_call("workspace.files.read", {"file_id": "selected"})
            if turn == 2:
                await asyncio.wait_for(waiting.wait(), 5)
                return dict(action="relay", to="T2", attempt=1, ref=1, purpose="lead")
            raise ChatLeaseLost()

        self.respond = respond
        with self.assertRaises(asyncio.CancelledError):
            self.loop.run(self.invoke())
        self.runtime = ChatToolPersistence(self.sessions, self.runtime.claim)
        self.runtime.verify()
        result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)
        self.assertEqual(len(self.seen["b"]), 1)
        rows = self.progress()["team"]["tasks"]
        self.assertEqual([r["reason"] for r in rows], ["interrupted", "interrupted"])
        self.assertEqual(rows[0]["unconfirmed_count"], 1)
        self.assertEqual(rows[0]["evidence_count"], 1)
        self.assertFalse(self.seen["parent"][1]["team"]["exchanges"][0]["delivered"])
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 3)

    def test_resume_interrupted_verify_without_delivery_credit(self):
        from app.services.chat_run_service import ChatLeaseLost
        from app.services.chat_tool_runtime import ChatToolPersistence

        waiting = asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    board = body["team"]
                    return board["continue_option"]
                if turn == 3:
                    return plan_call("workspace.files.read", {"file_id": "selected"})
            elif name == "b":
                if turn == 1:
                    waiting.set()
                    await asyncio.sleep(10)
                    self.fail("接管不得重启成员")
                if turn == 2:
                    return plan_call("workspace.files.read", {"file_id": body["member"]["rechecks"][0]["file_id"]})
            elif turn == 1:
                return plan_call("workspace.files.read", {"file_id": "selected"})
            elif turn == 2:
                await asyncio.wait_for(waiting.wait(), 5)
                return dict(action="relay", to="T2", attempt=1, ref=1, purpose="verify")
            else:
                raise ChatLeaseLost()
            return dict(action="finish")

        self.respond = respond
        with self.assertRaises(asyncio.CancelledError):
            self.loop.run(self.invoke())
        self.runtime = ChatToolPersistence(self.sessions, self.runtime.claim)
        self.runtime.verify()
        result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)
        initial = self.seen["parent"][1]["team"]
        self.assertFalse(initial["pending_verifications"][0]["delivered"])
        self.assertFalse(self.seen["b"][1]["member"]["inbox"])
        first, second = self.progress()["team"]["tasks"]
        self.assertEqual(first["unconfirmed_count"], 1)
        self.assertEqual(second["recheck_read_count"], 1)
        self.assertNotIn("delivered_count", second)
        self.assertNotIn("pending_verify_count", second)

    def test_pause_and_resume_after_batch(self):
        from app.services.chat_agent_wait import ChatAgentWait
        from app.services.chat_run_service import ChatRunService
        from app.services.chat_tool_runtime import ChatToolPersistence

        url = f"/chat/runs/{self.rid}/goal"

        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team(delegate("a"))
            if name == "a" and turn == 1:
                public = self.client.get(url).json()
                paused = self.client.post(url, json={"action": "pause", "revision": public["revision"]})
                self.assertEqual(paused.status_code, 200, paused.text)
                return plan_call("workspace.files.read", {"file_id": "selected"})
            if name == "parent" and turn == 2:
                self.assertEqual(body["team"]["tasks"][0]["status"], "completed")
                return plan_call("workspace.files.read", {"file_id": "selected"})
            return dict(action="finish")

        self.respond = respond
        with self.assertRaises(ChatAgentWait) as waiting:
            self.loop.run(self.invoke())
        with self.sessions() as db:
            self.assertTrue(ChatRunService(db).park_for_tools(self.runtime.claim, waiting.exception))
        public = self.client.get(url).json()
        self.assertEqual(public["phase"], "paused")
        self.assertEqual(self.client.post(url, json={"action": "resume", "revision": public["revision"]}).status_code, 200)
        with self.sessions() as db:
            self.runtime = ChatToolPersistence(self.sessions, ChatRunService(db).claim_next("replacement"))
        self.runtime.verify()
        result = self.loop.run(self.invoke())
        self.assertIn("body-selected", result.context_text)
        self.assertEqual(len(self.seen["a"]), 2)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 2)


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需隔离 PostgreSQL")
class TeamPostgres(TeamGraph):
    database = fixtures.PostgresScheduleTests.database
