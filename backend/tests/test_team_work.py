"""共享查证任务在真实 Worker 中的认领、读取、交接与拒绝路径。"""

import asyncio
import json
import os
import unittest
from unittest.mock import patch
from copy import deepcopy

from app.models.chat_run import ChatRun
from app.models.project_file import ProjectFile
from backend.tests import test_workspace_schedules as fixtures
from backend.tests.test_agent_team import delegate, team
from backend.tests.test_auto_agent import plan_call
from backend.tests.test_team_exchange import WorkerFixture, read


class WorkWorker(WorkerFixture):
    async def complete_chat(self, **kwargs):
        body = json.loads(kwargs["messages"][-1]["content"])
        if options := body.get("member", {}).get("create_options"):
            action = json.dumps(options[0]["decision"], separators=(",", ":"))
            self.assertIn(action, kwargs["messages"][0]["content"])
        return await super().complete_chat(**kwargs)

    def test_changing_search_terms_keeps_pages_but_not_progress(self):
        from app.services.tools.run_policy import resolve_tool_run_policy

        limit = resolve_tool_run_policy("auto").stagnant_limit
        with self.sessions.begin() as db:
            db.get(ProjectFile, "selected").parsed_text = " ".join(f"word{n}" for n in range(1, limit + 2))

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a", file_ids=["selected"]))
                if turn == 2:
                    return read("selected")
                return
            if turn > 2:
                self.assertEqual(body["progress"]["progress_signal"], "none")
                self.assertEqual(body["progress"]["stagnant_rounds"], turn - 2)
                self.assertEqual(body["execution"]["total_sources"], turn - 1)
                self.assertEqual(body["decision_options"]["publish"], {"action": "create", "ref": 1})
                self.assertEqual(body["decision_options"]["finish"], {"action": "finish"})
            return plan_call("workspace.files.search", {"query": f"word{turn}"})

        board = self.exercise(respond)
        self.assertEqual(len(self.seen["a"]), limit + 1)
        self.assertEqual(board["tasks"][0]["reason"], "partial")
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], limit + 2)
        self.assertNotIn("work", self.seen["parent"][1]["team"])
        self.assertEqual(len(self.sources), 1)

    def test_member_free_to_finish_without_publishing(self):
        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a", file_ids=["selected"]))
                if turn == 2:
                    return read("selected")
                return
            if turn < 3:
                return plan_call("workspace.files.search", {"query": "body" if turn == 1 else "selected"})
            options = body["decision_options"]
            self.assertEqual(options["published"], 0)
            self.assertEqual(options["read"]["calls"][0]["arguments"], {"file_id": "selected"})
            return options["finish"]

        board = self.exercise(respond)
        self.assertEqual(board["tasks"][0]["status"], "completed")
        self.assertNotIn("work", self.seen["parent"][1]["team"])

    def named_search(self, *, require_read=False):
        filename = "归档样本.md"
        with self.sessions.begin() as db:
            db.get(ProjectFile, "selected").file_name = filename
        goal = ("请读取工作区文件" if require_read else "在工作区搜索") + f"《{filename}》，将命中发布到共享查证待办"

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(dict(delegate("a"), goal=goal),
                                dict(delegate("b", depends_on=["a"]), goal="主动接单，独立核对原文并登记完成"))
                if turn == 2:
                    self.assertIn("T1", body["team"]["unverified"])
                    return read("selected")
                return
            member = body["member"]
            if name == "a":
                if turn == 1:
                    listing = plan_call("workspace.files.list")
                    search = plan_call("workspace.files.search", {"query": filename}, call_id="find")
                    return dict(action="call", calls=listing["calls"] + search["calls"],
                                requirements=[dict(kind="resource", anchor=filename, target=filename)])
                if turn == 2:
                    self.assertEqual(member["create_options"], [
                        dict(kind="workspace_file_search", decision=dict(action="create", ref=2))])
                    self.assertIn("先交接", body["file_goal_hint"])
                    self.assertNotIn("直接用 workspace.files.read", body["file_goal_hint"])
                    return member["create_options"][0]["decision"]
                self.assertEqual(body["requirements"][0]["status"], "unverified")
                return
            if turn == 1:
                return member["claim_option"]
            if turn == 2:
                self.assertEqual(body["tools"][0]["tool_key"], "workspace.files.read")
                args = member["read_option"]["calls"][0]["arguments"]
                self.assertEqual(args, dict(file_id="selected", expected_revision_id=member["work"][0]["locator"]["revision_id"]))
                return member["read_option"]
            if turn == 3:
                self.assertNotIn("read_option", member)
                return member["complete_option"]

        return self.exercise(respond)

    def test_declared_candidate_can_be_handed_off_without_faking_a_read(self):
        public = self.named_search()
        self.assertEqual([row["status"] for row in public["tasks"]], ["completed", "completed"])
        self.assertEqual(self.seen["parent"][1]["team"]["work"][0]["status"], "completed")
        self.assertEqual(self.seen["parent"][1]["team"]["tasks"][0]["locators"][0]["kind"], "workspace_file_search")
        self.assertEqual(len(self.sources), 1)

    def test_search_handoff_does_not_replace_mandatory_read(self):
        public = self.named_search(require_read=True)
        self.assertEqual([row["reason"] for row in public["tasks"]], ["partial", "dependency_failed"])
        self.assertNotIn("b", self.seen)

    def test_search_work_release_resume_and_parent_verification(self):
        def update(action, revision):
            return dict(action=action, work_id="W1", revision=revision)

        async def respond(name, turn, body):
            if name == "parent":
                board = body["team"]
                if turn == 1:
                    return team(delegate("a", file_ids=["selected"]), delegate("b", depends_on=["a"]))
                if turn == 2:
                    self.assertTrue(board["work"][0]["ready"])
                    self.assertNotIn("owner", board["work"][0])
                    return team(delegate("c"), delegate("d", file_ids=["unselected"]), version=board["version"])
                if turn == 3:
                    self.assertIn("T3", board["unverified"])
                    return read("selected")
                return
            member = body["member"]
            if name == "a":
                if turn == 1:
                    return plan_call("workspace.files.search", {"query": "selected"})
                if turn == 2:
                    self.assertEqual(member["create_options"], [
                        dict(kind="workspace_file_search", decision=dict(action="create", ref=1))])
                    return member["create_options"][0]["decision"]
                self.assertNotIn("create_options", member)
                self.assertNotIn("claim_option", member)
                self.assertFalse(member["work"][0]["claimable"])
                self.assertEqual(member["work_result"], dict(action="create", success=True, status="pending",
                    work_id="W1", revision=1, actor=member["address"], ref=1))
                if turn == 3:
                    return dict(action="create", ref=1)
                self.assertEqual(member["work_error"], "duplicate")
                self.assertIn("不能再次 create", body["correction"])
            if name == "b":
                if turn == 1:
                    self.assertEqual(member["claim_option"], update("claim", 1))
                    return member["claim_option"]
                if turn == 2:
                    self.assertNotIn("claim_option", member)
                    self.assertTrue(member["work"][0]["mine"])
                    self.assertEqual(member["work_result"]["action"], "claim")
                    self.assertEqual(member["work_result"]["revision"], 2)
                    self.assertEqual(body["progress"]["progress_signal"], "none")
                    return update("release", 2)
                self.assertEqual(member["work_result"]["action"], "release")
            if name == "c":
                work = member["work"][0]
                if turn == 1:
                    self.assertTrue(work["claimable"])
                    self.assertEqual(member["claim_option"], update("claim", 3))
                    return member["claim_option"]
                if turn == 2:
                    return update("complete", 4)
                if turn == 3:
                    self.assertEqual(member["work_error"], "missing_read")
                    return read(work["locator"]["file_id"])
                if turn == 4:
                    self.assertTrue(work["covered"])
                    self.assertEqual(member["complete_option"], update("complete", 4))
                    return dict(action="finish")
                if turn == 5:
                    self.assertIn("work_reminder", member)
                    self.assertEqual(body["progress"]["progress_signal"], "none")
                    return member["complete_option"]
                self.assertNotIn("complete_option", member)
                self.assertNotIn("work_reminder", member)
                self.assertEqual(member["work_result"]["status"], "completed")
                self.assertEqual(member["work_result"]["actor"], member["address"])
            if name == "d":
                self.assertEqual(member["work"], [])
                if turn == 1:
                    return update("claim", 3)
                self.assertEqual(member["work_error"], "unavailable")

        public = self.exercise(respond)
        self.assertNotIn("work", public)
        from sqlalchemy import select
        from app.models.chat_run import ChatRunEvent
        with self.sessions() as db:
            events = [json.loads(item) for item in db.scalars(select(ChatRunEvent.event_json)
                      .filter_by(run_id=self.rid).order_by(ChatRunEvent.sequence))]
        boards = [event["team_board"] for event in events if event["type"] == "team_board"]
        self.assertNotIn("work_counts", boards[0])
        self.assertIn(dict(in_progress=1, completed=0), [board.get("work_counts") for board in boards])
        self.assertEqual(boards[-1]["work_counts"], dict(in_progress=0, completed=1))
        self.assertNotIn("locator", str(boards))
        result = self.seen["parent"][2]["team"]["work"][0]
        self.assertEqual((result["status"], result["revision"], result["owner"]["id"]), ("completed", 5, "T3"))
        self.assertEqual(result["locator"]["file_id"], "selected")
        self.assertEqual(len(self.sources), 1)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 8)

    def test_work_competing_claims_use_independent_connections(self):
        import threading
        from app.services.agent_team import work
        from app.services.agent_team.member import Member

        rendezvous = threading.Barrier(2, timeout=8)
        peers = asyncio.Barrier(2)
        connections = set()
        state = threading.local()
        authorize = Member.authorize
        lock_run = work.lock_run

        def synchronized(db, persistence):
            if getattr(state, "claim", False):
                connections.add(id(db.connection().connection.driver_connection))
                rendezvous.wait()
            return lock_run(db, persistence)

        async def independent(member, *, round_cost_ms=0, **kwargs):
            if getattr(kwargs.get("decision"), "action", None) != "claim":
                return await authorize(member, round_cost_ms=round_cost_ms, **kwargs)

            # 模拟两个没有共享 asyncio.Lock 的进程，同时执行生产路径上的独立数据库事务。
            def submit():
                state.claim = True
                try:
                    member._authorize(**kwargs)
                finally:
                    state.claim = False

            await asyncio.to_thread(submit)

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b", depends_on=["a"]), delegate("c", depends_on=["a"]))
                if turn == 2:
                    return read("selected")
                return
            if name == "a":
                if turn == 1:
                    return read("selected")
                if turn == 2:
                    return dict(action="create", ref=1)
                return
            member = body["member"]
            item = member["work"][0]
            if turn == 1:
                self.assertTrue(item["claimable"])
                return dict(action="claim", work_id=item["id"], revision=item["revision"])
            if turn == 2:
                await asyncio.wait_for(peers.wait(), 8)
                if item["mine"]:
                    return read(item["locator"]["file_id"])
                self.assertEqual(member["work_error"], "stale_revision")
            elif turn == 3:
                return dict(action="complete", work_id=item["id"], revision=item["revision"])

        with patch.object(work, "lock_run", synchronized), patch.object(Member, "authorize", independent):
            self.exercise(respond)
        self.assertEqual(len(connections), 2)
        self.assertCountEqual([self.seen[name][1]["member"]["work"][0]["mine"] for name in "bc"], [True, False])
        item = self.seen["parent"][1]["team"]["work"][0]
        self.assertEqual((item["status"], item["revision"]), ("completed", 3))
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 6)

    def test_finish_twice_returns_read_but_unsubmitted_work(self):
        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b", depends_on=["a"]))
                if turn == 2:
                    return read("selected")
                return
            if name == "a":
                if turn == 1:
                    return read("selected")
                if turn == 2:
                    return dict(action="create", ref=1)
                return
            if turn == 1:
                return dict(action="claim", work_id="W1", revision=1)
            if turn == 2:
                return read("selected")
            self.assertEqual(body["member"]["complete_option"], dict(action="complete", work_id="W1", revision=2))
            return dict(action="finish")

        self.exercise(respond)
        self.assertEqual(len(self.seen["b"]), 4)
        self.assertIn("work_reminder", self.seen["b"][-1]["member"])
        item = self.seen["parent"][1]["team"]["work"][0]
        self.assertEqual((item["status"], item["revision"]), ("pending", 3))
        self.assertNotIn("owner", item)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 5)

    def test_work_budget_exhaustion_rolls_back_creation(self):
        from app.services import team_budget

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"))
                if turn == 2:
                    return read("selected")
                return
            if turn == 1:
                return read("selected")
            with self.sessions.begin() as db:
                run = db.get(ChatRun, self.rid, with_for_update=True)
                from backend.tests.test_team_budget import legacy_limits
                legacy_limits(run)
                team_budget.charge_child(run, tools=team_budget.remaining(run)["tools"])
            return dict(action="create", ref=1)

        board = self.exercise(respond)
        self.assertEqual(board["tasks"][0]["reason"], "budget_exhausted")
        self.assertNotIn("work", self.seen["parent"][1]["team"])
        self.assertEqual(len(self.sources), 1)

    def test_late_work_offered_once_and_cancelled_owner_returns_it(self):
        waiting, created = asyncio.Event(), asyncio.Event()

        async def respond(name, turn, body):
            if name == "parent":
                if turn == 1:
                    return team(delegate("a"), delegate("b"))
                if turn == 2:
                    self.assertTrue(body["team"]["work"][0]["ready"])
                    return team(delegate("c"), version=body["team"]["version"])
                if turn == 3:
                    return read("selected")
                return
            member = body["member"]
            if name == "a":
                if turn == 1:
                    return read("selected")
                if turn == 2:
                    await asyncio.wait_for(waiting.wait(), 5)
                    return dict(action="create", ref=1)
                created.set()
            if name == "b":
                if turn == 1:
                    self.assertFalse(member["work"])
                    waiting.set()
                    await asyncio.wait_for(created.wait(), 5)
                    return
                if turn == 2:
                    self.assertEqual(body["progress"]["progress_signal"], "none")
                    self.assertTrue(member["work"][0]["claimable"])
                    return dict(action="claim", work_id="W1", revision=1)
                self.assertTrue(member["work"][0]["mine"])
                board = self.progress()["team"]
                response = self.client.post(f"/chat/runs/{self.rid}/team/cancel",
                    json={"task_id": "T2", "version": board["version"]})
                self.assertEqual(response.status_code, 200)
                await asyncio.sleep(8)
                self.fail("已取消成员仍在运行")
            if name == "c":
                if turn == 1:
                    return dict(action="claim", work_id="W1", revision=3)
                if turn == 2:
                    return read(member["work"][0]["locator"]["file_id"])
                if turn == 3:
                    return dict(action="complete", work_id="W1", revision=4)

        board = self.exercise(respond)
        self.assertEqual(board["tasks"][1]["status"], "cancelled")
        self.assertEqual(len(self.seen["b"]), 3)
        self.assertEqual(self.seen["parent"][2]["team"]["work"][0]["status"], "completed")


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需隔离 PostgreSQL")
class WorkPostgres(WorkWorker):
    database = fixtures.PostgresScheduleTests.database


class WorkRules(unittest.TestCase):
    def test_progress_separates_file_versions_and_read_pages_without_query_credit(self):
        from app.services.agent_team.work import progress_count
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.schemas import ExternalSource

        scope = FileScope(ToolRestriction(deny=frozenset({"blocked"})), frozenset())

        def source(op, **metadata):
            return ExternalSource("workspace_file_" + op, "workspace", "文件", "正文",
                                  metadata=dict(tool_key="workspace.files." + op, **metadata))

        hit = source("search", page_id="p1", file_id="a", revision_id="v1")
        new_query = source("search", page_id="p2", file_id="a", revision_id="v1")
        revised = source("search", page_id="p3", file_id="a", revision_id="v2")
        same = source("list", page_id="p4", raw=dict(files=[dict(file_id="a", revision_id="v1"),
                                                             dict(file_id="blocked", revision_id="v2")]))
        more = source("list", page_id="p5", raw=dict(files=[dict(file_id="b", revision_id="v3")]))
        page = source("read", file_id="a", revision_id="v1", line_start=1, start_char=0,
                      page_body_chars=2, next_line=2, next_char=0)
        end = source("read", file_id="a", revision_id="v1", line_start=2, start_char=0, page_body_chars=2)
        self.assertEqual(progress_count([hit, new_query, same], [new_query, same], scope), 0)
        self.assertEqual(progress_count([hit, new_query, same], [hit, new_query, same], scope), 1)
        self.assertEqual(progress_count([hit, more, revised], [more, revised], scope), 2)
        self.assertEqual(progress_count([hit, page, end], [page, end], scope), 2)
        self.assertEqual(progress_count([end, hit, page], [end], scope), 1)
        self.assertEqual(progress_count([page, new_query], [new_query], scope), 0)

    def test_handoff_requires_current_creator_matching_candidate_and_no_other_gaps(self):
        from types import SimpleNamespace
        from app.services.agent_team import exchange, work
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.schemas import ExternalSource

        scope = FileScope(ToolRestriction(), frozenset(), candidates=(("a.md", "a"), ("b.md", "b")))
        address = dict(id="T1", member="M1", attempt=2)
        member = SimpleNamespace(task_id="T1", peers={"T1": exchange.Peer(address, scope)}, hints={})
        source = ExternalSource("workspace_file_search", "workspace", "a.md", "命中", metadata=dict(
            file_id="a", revision_id="v", tool_key="workspace.files.search"))
        req = dict(kind="resource", workspace_target="file_name:a.md", target="a.md")
        published = dict(creator=address, mine=False, ready=True, status="pending", locator=work.candidate([source], 1))

        def allowed(*items, extra=(), **hints):
            member.hints = dict(work=items, **hints)
            requirements = [req, *extra]
            return work.handed_off(member, requirements, [dict(status="unverified")] * len(requirements), [source])

        self.assertTrue(allowed(published))
        self.assertFalse(allowed())
        self.assertFalse(allowed(dict(published, creator=dict(address, attempt=1))))
        self.assertFalse(allowed(dict(published, creator=dict(address, member="M2"))))
        self.assertFalse(allowed(dict(published, locator=dict(published["locator"], revision_id="old"))))
        self.assertFalse(allowed(dict(published, ready=False)))
        self.assertFalse(allowed(published, extra=[dict(req, target="b.md", workspace_target="file_name:b.md")]))
        self.assertFalse(allowed(published, extra=[dict(kind="page_coverage")]))
        self.assertFalse(allowed(published, received=[dict(purpose="verify", covered=False)]))
        self.assertFalse(allowed(published, rechecks=[published["locator"]]))

    def test_read_option_follows_visible_definition_current_owner_and_revision(self):
        from types import SimpleNamespace
        from app.services.agent_team import work
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.schemas import ExternalSource

        owner = dict(id="b", member="b", attempt=1)
        peer = SimpleNamespace(address=owner, scope=FileScope(ToolRestriction(), frozenset()))
        member = SimpleNamespace(peers={"b": peer}, task_id="b", hints={})
        ref = dict(kind="workspace_file_read", file_id="f", revision_id="v", line_start=3, start_char=7,
                   next_line=7, next_char=0)
        item = dict(id="W1", status="in_progress", owner=owner, locator=ref, blocked_by=[])
        tools = [dict(tool_key="workspace.files.read", read_only=True)]

        def suggest(sources=(), candidates=tools):
            work.prepare(member, [item], sources)
            return work.read_option(member.hints, candidates, sources)

        self.assertIsNone(suggest(candidates=[]))
        self.assertEqual(suggest()["calls"][0]["arguments"],
                         dict(file_id="f", expected_revision_id="v", start_line=3, start_char=7))
        page = ExternalSource("workspace_file_read", "workspace", "文件", "正文", metadata=dict(
            ref, tool_key="workspace.files.read", page_body_chars=2, next_line=5, next_char=4))
        self.assertEqual(suggest([page])["calls"][0]["arguments"],
                         dict(file_id="f", expected_revision_id="v", start_line=5, start_char=4))
        page.metadata["revision_id"] = "other"
        self.assertEqual(suggest([page]), suggest())
        item["owner"] = dict(owner, attempt=2)
        self.assertIsNone(suggest())
        item["owner"] = owner
        peer.scope = FileScope(ToolRestriction(deny=frozenset({"f"})), frozenset())
        self.assertIsNone(suggest())

    def test_create_options_follow_source_numbers_visibility_and_limit(self):
        from types import SimpleNamespace
        from app.services.agent_team import work
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.schemas import ExternalSource

        scope = FileScope(ToolRestriction(deny=frozenset({"hidden"})), frozenset())
        member = SimpleNamespace(peers={"T1": SimpleNamespace(scope=scope)}, task_id="T1", hints={"work": []})

        def source(op, file_id, **metadata):
            return ExternalSource("workspace_file_" + op, "workspace", "私有", "原文", metadata=dict(
                tool_key="workspace.files." + op, file_id=file_id, revision_id="v", **metadata))

        sources = [source("list", "list"), source("search", "hidden"),
                   source("search", "old", agent_evidence_stale=True),
                   source("read", "trimmed", page_body_chars=20, line_start=1, start_char=0),
                   source("search", "hit"), source("search", "hit"),
                   source("read", "second", page_body_chars=2, line_start=1, start_char=0)]
        first = dict(kind="workspace_file_search", decision=dict(action="create", ref=5))
        second = dict(kind="workspace_file_read", decision=dict(action="create", ref=7))
        self.assertEqual(work.create_options(member, sources, 1), [first])
        self.assertEqual(work.create_options(member, sources, 5), [first, second])
        member.hints["work"] = [dict(locator=work.candidate(sources, 5))]
        self.assertEqual(work.create_options(member, sources, 5), [second])

    def test_reject_unbound_targets_and_forged_arguments(self):
        from pydantic import ValidationError
        from app.services.agent_team import exchange, work
        from app.services.tools.validation import ToolSchemaValidationError

        for extra in (dict(file_id="private"), dict(goal="私有正文"), dict(ref=True)):
            with self.assertRaises(ValidationError):
                exchange.MemberDecision.model_validate(dict({"action": "create", "ref": 1}, **extra))
        for fields in (dict(action="create", ref=1, focus="私有指令"), dict(action="claim", work_id="W1"),
                       dict(action="finish", revision=1), dict(action="release", work_id="W1", revision=1, ref=1)):
            with self.assertRaises(ToolSchemaValidationError):
                exchange.validate(exchange.MemberDecision.model_validate(fields))
        with self.assertRaises(ToolSchemaValidationError):
            work.candidate([], 1)

    def test_dependencies_ownership_pages_and_cascading_revocation(self):
        from types import SimpleNamespace
        from app.services.agent_team import exchange, work
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.schemas import ExternalSource
        from app.services.tools.validation import ToolSchemaValidationError

        scope = FileScope(ToolRestriction(), frozenset())
        peers = {key: exchange.Peer(dict(id=key, member=key, attempt=1), scope) for key in "abcd"}
        tasks = [dict(peer.address, status="running", reason="") for peer in peers.values()]
        members = {key: SimpleNamespace(task_id=key, peers=peers, hints={}) for key in peers}
        pool = []

        def page(key, line, end=None, revision="v"):
            return ExternalSource("workspace_file_read", "workspace", "私有", "原文", metadata=dict(
                tool_key="workspace.files.read", file_id=key, revision_id=revision, line_start=line,
                start_char=0, next_line=end, next_char=0 if end else None, page_body_chars=2))

        def submit(key, action, sources=(), **fields):
            member = members[key]
            work.prepare(member, pool, sources)
            decision = exchange.MemberDecision(action=action, **fields)
            exchange.validate(decision)
            work.apply(member, pool, decision, sources, None, None, None)

        with patch.object(work, "verify_locators"):
            submit("a", "create", [page("f", 1)], ref=1)
            with self.assertRaises(ToolSchemaValidationError):
                submit("d", "create", [page("f", 1)], ref=1)
            with self.assertRaises(ToolSchemaValidationError):
                submit("d", "create", [page("g", 1)], ref=1, blocked_by=["W2"])
            submit("d", "create", [page("g", 1)], ref=1, blocked_by=["W1"])
        self.assertNotIn("原文", str(pool))
        for key, item in (("a", "W1"), ("b", "W2")):
            with self.assertRaises(ToolSchemaValidationError):
                submit(key, "claim", work_id=item, revision=1)
        submit("b", "claim", work_id="W1", revision=1)
        for action in ("claim", "release", "complete"):
            with self.assertRaises(ToolSchemaValidationError):
                submit("c", action, work_id="W1", revision=2)
        for pages in ([page("f", 1, 2)], [page("f", 1, 2), page("f", 2, revision="other")]):
            with self.assertRaises(ToolSchemaValidationError):
                submit("b", "complete", pages, work_id="W1", revision=2)
        submit("b", "complete", [page("f", 1, 2), page("f", 2)], work_id="W1", revision=2)
        # 规划时就绪，但提交前前置项失去核验人。W2 版本未变，仍须按最新依赖裁决。
        work.prepare(members["c"], pool, [])
        self.assertTrue(members["c"].hints["work"][1]["claimable"])
        stale = deepcopy(pool)
        work.reconcile(stale, [dict(t, status="cancelled") if t["id"] == "b" else t for t in tasks])
        self.assertEqual(stale[1]["revision"], 1)
        with self.assertRaises(ToolSchemaValidationError):
            work.apply(members["c"], stale, exchange.MemberDecision(action="claim", work_id="W2", revision=1),
                       [], None, None, None)
        submit("c", "claim", work_id="W2", revision=1)
        submit("c", "complete", [page("g", 1)], work_id="W2", revision=2)
        from app.services.agent_team.board import seal
        from app.services.chat_tool_runtime import ChatToolStateUnavailable
        progress = dict(team_round=1, team_receipt=seal("run", dict(round=1, work=pool)))
        self.assertEqual(work.public_work_counts("run", progress, tasks, 2), {"completed": 2, "in_progress": 0})
        with self.assertRaises(ChatToolStateUnavailable):
            work.public_work_counts("other", progress, tasks, 2)
        with self.assertRaises(ChatToolStateUnavailable):
            work.public_work_counts("run", dict(progress, team_round=2), tasks, 2)
        tasks[1].update(status="failed", reason="access_denied")
        self.assertEqual(work.public_work_counts("run", progress, tasks, 2), {"completed": 0, "in_progress": 0})
        self.assertTrue(work.reconcile(pool, tasks))
        self.assertEqual([item["ready"] for item in work.view(pool)], [True, False])
        self.assertTrue(all("owner" not in item and item["revision"] == 4 for item in pool))
        tasks[0]["status"] = "cancelled"
        self.assertTrue(work.reconcile(pool, tasks))
        self.assertEqual(list(work.view(pool)), [])
        self.assertEqual(work.public_work_counts("run", progress, tasks, 2), {"completed": 0, "in_progress": 0})
        self.assertTrue(all("locator" not in item for item in pool))
        self.assertFalse(work.reconcile(pool, tasks))
