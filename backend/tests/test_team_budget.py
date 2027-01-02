"""显式授权、父子共享计数和带版本的单项取消。"""

import json
import os
import unittest
from unittest.mock import patch

from app.api.routes.chat_runs import router
from app.models.chat_run import ChatRun
from app.services import team_budget
from app.services.chat_run_service import ChatRunService
from app.services.chat_tool_runtime import ChatToolPersistence
from app.services.research_scope import current_scope
from backend.tests import test_workspace_schedules as unit


def legacy_limits(run):
    progress = json.loads(run.tool_progress_json)
    progress["team_budget"]["limits"].update(requests=61, tools=48)
    run.tool_progress_json = json.dumps(progress)


class TeamBudget(unit.Fixture):
    database = unit.ScheduleTests.database

    def setUp(self):
        super().setUp()
        self.client.app.include_router(router)
        self.enterContext(patch.dict(os.environ, AIWS_TEAM_MODE="1"))
        self.body = dict(conversation_id="source", content="请核对测试资料", client_request_id="team",
                         tool_run_mode="auto", team_mode=True)

    def submit(self, **overrides):
        return self.client.post("/chat/runs", json={**self.body, **overrides})

    def start(self):
        response = self.submit()
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(response.json()["team_mode"])
        self.assertEqual(response.json()["team_board"], {"version": 0, "tasks": []})
        self.assertIn("goal_control", response.json())
        self.rid = response.json()["id"]
        with self.sessions() as db:
            claim = ChatRunService(db).claim_next("worker")
        self.runtime = ChatToolPersistence(self.sessions, claim)
        self.runtime.verify()
        self.assertTrue(self.runtime.team_mode)

    def test_selected_knowledge_preserved_for_parent_only(self):
        from app.services.chat_handoff import _spec

        selection = dict(knowledge_base_id="kb1", knowledge_base_ids=["kb1", "kb2"])
        response = self.submit(content="读取并核实 a.md", **selection)
        self.assertEqual(response.status_code, 202, response.text)
        with self.sessions() as db:
            run = db.get(ChatRun, response.json()["id"])
            payload = json.loads(run.request_json)["payload"]
            self.assertTrue(payload["team_mode"])
            self.assertEqual({key: payload[key] for key in selection}, selection)
            self.assertIsNone(_spec(run))

    def test_permission_scope_and_default_idempotency(self):
        self.assertTrue(self.client.get("/assistant/status").json()["team_mode"])
        with patch.dict(os.environ, AIWS_TEAM_MODE="0"):
            self.assertFalse(self.client.get("/assistant/status").json()["team_mode"])
            self.assertEqual(self.submit().status_code, 403)
        self.uid = "other"
        self.assertEqual(self.submit().status_code, 403)
        self.uid = "owner"
        for overrides in [dict(team_mode="true"), dict(team_mode=1), dict(parallel_analysis=True),
                          dict(conversation_id=None), dict(conversation_id="bad"), dict(tool_run_mode="quick_chat"),
                          dict(knowledge_base_ids=["kb"] * 11), dict(web_search_enabled=True), dict(skill_key="skill")]:
            self.assertEqual(self.submit(**overrides).status_code, 422, overrides)
        old = self.submit(team_mode=False).json()
        self.body.pop("team_mode")
        self.assertEqual(self.submit().json()["id"], old["id"])
        self.assertEqual(self.submit(team_mode=True).status_code, 409)
        with self.sessions() as db:
            self.assertNotIn("team_mode", db.get(ChatRun, old["id"]).request_json)

    def test_planner_busy_retry_spends_parent_request_and_tokens_once(self):
        self.start()
        first = self.runtime.reserve_planning_tokens(53, 200, round_index=1)
        retry = self.runtime.reserve_planning_tokens(53, 200, round_index=1, continuation=first, busy_delay=0)
        self.runtime.check_planning_retry(1, retry, disclosures=[])
        with self.sessions() as db:
            run = db.get(ChatRun, self.rid)
            ledger = json.loads(run.tool_progress_json)["team_budget"]
            self.assertEqual(ledger["used"], dict(requests=2, tools=0, planning_tokens=106))
            self.assertEqual(run.model_attempts, 0)

    def test_shared_counts_continue_past_old_caps_after_recovery(self):
        self.start()
        with self.sessions.begin() as db:
            run = self.runtime._lock(db)
            for _ in range(64):
                team_budget.charge_child(run, requests=1, tools=1, planning_tokens=4)
            left = team_budget.remaining(run)
            self.assertIsNone(left["requests"])
            self.assertIsNone(left["tools"])
            with self.assertRaises(team_budget.TeamBudgetExceeded):
                team_budget.charge_child(run, planning_tokens=left["planning_tokens"] + 1)
        resumed = ChatToolPersistence(self.sessions, self.runtime.claim)
        resumed.verify()
        resumed.reserve_planning_tokens(10, 100)
        with self.sessions.begin() as db:
            run = resumed._lock(db)
            team_budget.charge_parent(run, tools=1)
            self.assertEqual(json.loads(run.tool_progress_json)["team_budget"]["used"],
                             dict(requests=65, tools=65, planning_tokens=266))
            progress = json.loads(run.tool_progress_json)
            ledger = progress["team_budget"]
            for malformed in ([], {"limits": {}, "used": {}}, {"limits": dict(ledger["limits"], tools=True),
                                                               "used": ledger["used"]}):
                run.tool_progress_json = json.dumps({**progress, "team_budget": malformed})
                with self.assertRaises(team_budget.TeamBudgetExceeded):
                    team_budget.charge_child(run, requests=1)
            run.tool_progress_json = json.dumps(progress)
            run.status = "cancel_requested"
            with self.assertRaises(team_budget.TeamBudgetExceeded):
                team_budget.charge_child(run, requests=1)

    def test_shared_across_parent_child_and_recovery(self):
        self.start()
        runtime = self.runtime
        self.assertEqual(runtime.reserve_planning_tokens(53, 200), 53)
        with self.sessions.begin() as db:
            run = runtime._lock(db)
            self.assertIsNone(run.branch_requests)
            scope = current_scope(db, run.user_id, run.project_id, run.assistant_message_id)
            self.assertTrue(scope.allows("workspace.files.read"))
            for key in ["workspace.files.apply_edit", "web.exa.search", "sandbox.execute", "mcp.example"]:
                self.assertFalse(scope.allows(key))
            legacy_limits(run)
            left = team_budget.remaining(run)
            self.assertTrue(all(n > 0 for n in left.values()))
            team_budget.charge_child(run, **left)
            for key in left:
                with self.assertRaises(team_budget.TeamBudgetExceeded):
                    team_budget.charge_child(run, **{key: 1})
            self.assertTrue(all(n > 0 for n in team_budget.remaining(run, child=False).values()))
        resumed = ChatToolPersistence(self.sessions, runtime.claim)
        resumed.verify()
        self.assertEqual(resumed.reserve_planning_tokens(11, 200), 64)
        with self.sessions() as db:
            self.assertTrue(ChatRunService(db).start_generation(runtime.claim))
        with self.sessions() as db:
            ledger = json.loads(db.get(ChatRun, self.rid).tool_progress_json)["team_budget"]
            self.assertEqual(ledger["used"], dict(requests=left["requests"]+3, tools=left["tools"],
                                                  planning_tokens=left["planning_tokens"]+64))

    def test_locator_disclosure_rechecks_permission_and_revision_before_charging(self):
        from time import perf_counter
        from types import SimpleNamespace
        from app.models.project_file import ProjectFile
        from app.models.tool_config import WorkspaceToolSetting
        from app.services.agent_team.member import Member
        from app.services.chat_tool_runtime import ChatToolStateUnavailable
        from app.services.tool_invocation_runtime import InvocationRuntimeError
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.workspace_file_provenance import current_file_provenance, record_file_revision

        self.start()
        with self.sessions.begin() as db:
            run = self.runtime._lock(db)
            ref = current_file_provenance(db=db, project_file=db.get(ProjectFile, "selected"))
            hints = [dict(kind="workspace_file_search", file_id="selected", revision_id=ref["revision_id"])]
            progress = json.loads(run.tool_progress_json)
            progress["team"] = dict(version=1, tasks=[dict(id="T1", attempt=1, status="running")])
            run.tool_progress_json = json.dumps(progress)
        scope = FileScope(ToolRestriction(), frozenset())
        member = Member(self.runtime, "T1", 1, SimpleNamespace(scope=SimpleNamespace(file_scope=scope)),
                        {"locators": hints}, perf_counter()+30)
        member._authorize(requests=1, planning_tokens=21)
        self.assertEqual(self.runtime.reserve_planning_tokens(31, 100, team_locators=hints), 31)
        before = self.runtime.shared_remaining()

        def expect_denied():
            with self.assertRaises(ChatToolStateUnavailable):
                self.runtime.reserve_planning_tokens(1, 100, team_locators=hints)
            with self.assertRaises(InvocationRuntimeError):
                member._authorize(requests=1, planning_tokens=1)
            self.assertEqual(before, self.runtime.shared_remaining())

        with self.sessions.begin() as db:
            setting = WorkspaceToolSetting(project_id="p", tool_key="workspace.files.search", is_enabled=False)
            db.add(setting)
        expect_denied()
        with self.sessions.begin() as db:
            db.delete(setting)
            file = db.get(ProjectFile, "selected")
            record_file_revision(db, file, file.parsed_text, created_by="test")
        expect_denied()

    def test_missing_checkpoint_cannot_replay_dispatch_or_drop_receipts(self):
        from types import SimpleNamespace
        from app.services.agent_team.board import project, seal
        from app.services.chat_tool_runtime import ChatToolStateUnavailable
        from app.services.tools.run_policy import resolve_tool_run_policy

        self.start()
        task = dict(id="t", member="a", depends_on=[], status="completed", attempt=1, reason="", locators=[])
        board = dict(version=3, members=["a"], tasks=[task])
        with self.sessions.begin() as db:
            run = self.runtime._lock(db)
            scope = current_scope(db, run.user_id, run.project_id, run.assistant_message_id)
            progress = json.loads(run.tool_progress_json)
            progress.update(team=project(board), team_round=1, team_receipt=seal(run.id, dict(round=1, results=[task])))
            run.tool_progress_json = json.dumps(progress)
        guard = SimpleNamespace(scope=SimpleNamespace(research_scope=scope))
        service = SimpleNamespace(executor=SimpleNamespace(action_guard=guard), run_policy=resolve_tool_run_policy("auto"))
        context = SimpleNamespace(adaptive=True, service=service, skill_context=None)
        with self.assertRaisesRegex(ChatToolStateUnavailable, "缺少恢复数据"):
            self.runtime.validate_state(None, context, next_node="reserve")
        state = dict(round_index=2, agent_state={})
        with self.assertRaisesRegex(ChatToolStateUnavailable, "缺少已派发"):
            self.runtime.validate_state(state, context, next_node="plan")
        state["agent_state"]["team_state"] = seal(self.rid, board)
        self.runtime._verify_team_checkpoint(progress, state, "reserve")
        progress["team"]["version"] += 1
        with self.assertRaisesRegex(ChatToolStateUnavailable, "不一致"):
            self.runtime._verify_team_checkpoint(progress, state, "reserve")

    def test_cancel_only_selected_task_once(self):
        self.start()
        with self.sessions.begin() as db:
            run = self.runtime._lock(db)
            progress = json.loads(run.tool_progress_json)
            progress["team"] = dict(version=7, tasks=[
                dict(id=f"T{i}", member=f"M{i}", status="running", reason="", attempt=1, evidence_count=0,
                     depends_on=[]) for i in (1, 2)])
            run.tool_progress_json = json.dumps(progress)
        path = "/chat/runs/" + self.rid + "/team/cancel"
        data = dict(version=7, task_id="T1")
        self.uid = "other"
        self.assertEqual(self.client.post(path, json=data).status_code, 404)
        self.uid = "owner"
        self.assertEqual(self.client.post(path, json=dict(data, version=True)).status_code, 422)
        board = self.client.post(path, json=data).json()
        self.assertEqual([task["status"] for task in board["tasks"]], ["cancelled", "running"])
        self.assertEqual(self.client.post(path, json=data).status_code, 409)
        self.assertEqual(self.client.get("/chat/runs/" + self.rid).json()["team_board"], board)
        with self.sessions() as db:
            self.assertTrue(ChatRunService(db).finish(self.runtime.claim, status="cancelled"))
        final = self.client.get("/chat/runs/" + self.rid).json()["team_board"]
        self.assertTrue(all(task["status"] == "cancelled" for task in final["tasks"]))
        self.assertGreater(final["version"], board["version"])


class MemberLocators(unittest.TestCase):
    def test_reads_override_discovery_and_preserve_distinct_ranges(self):
        from app.services.agent_team.member import locators
        from app.services.tools.file_scope import FileScope, ToolRestriction
        from app.services.tools.schemas import ExternalSource

        def source(kind, **metadata):
            return ExternalSource("workspace_file_" + kind, "workspace", "资料", "正文",
                metadata=dict(tool_key="workspace.files." + kind, **metadata))

        scope = FileScope(ToolRestriction(deny=frozenset({"private"})), frozenset({"excluded.txt"}))
        files = [dict(file_id=str(i)) for i in range(1, 11)]
        files.extend([dict(file_id="private"), dict(file_id="other", file_name="excluded.txt")])
        listing = source("list", raw=dict(files=files))
        match = source("search", file_id="9", revision_id="v1")
        denied = source("read", file_id="private")
        discovery = [listing, denied, match, match, listing]
        refs = locators(discovery, scope)
        self.assertEqual([ref["file_id"] for ref in refs], ["9", "1", "2", "3", "4", "5", "6", "7", "8", "10"])
        self.assertEqual(refs[0]["kind"], "workspace_file_search")
        first = source("read", file_id="9", revision_id="v1", line_start=2, line_end=2, start_char=0)
        second = source("read", file_id="9", revision_id="v1", line_start=2, line_end=2, start_char=256)
        refs = locators([*discovery, first, second, first, listing], scope)
        self.assertEqual(refs, [dict(kind="workspace_file_read", file_id="9", revision_id="v1",
                                     line_start=2, line_end=2, start_char=offset) for offset in (0, 256)])

    def test_parent_must_cover_every_member_range_on_same_revision(self):
        from app.services.agent_team.board import missing_checks
        from app.services.tools.schemas import ExternalSource

        def page(start=0, end=None, **changes):
            metadata = dict(tool_key="workspace.files.read", file_id="f", revision_id="r",
                line_start=1, start_char=start, next_line=1 if end is not None else None,
                next_char=end, page_body_chars=2)
            return ExternalSource("workspace_file_read", "workspace", "资料", "正文", metadata={**metadata, **changes})

        def gaps(*sources):
            refs = [dict(kind="workspace_file_read", file_id="f", revision_id="r", line_start=1,
                         start_char=10, next_line=1, next_char=30)]
            return missing_checks(dict(tasks=[dict(locators=refs)]), sources)

        self.assertEqual(gaps(page()), [])
        self.assertEqual(gaps(page(20), page(0, 20)), [])
        for pages in [(page(revision_id="r2"),), (page(0, 10),), (page(30),),
                      (page(0, 19), page(20)), (page(0, 20), page(20, revision_id="r2")),
                      (page(0, 20), page(20, agent_evidence_stale=True)), (page(page_body_chars=20),)]:
            self.assertEqual(gaps(*pages), ["T1"])

    def test_search_only_needs_one_parent_read(self):
        from app.services.agent_team.board import missing_checks
        from app.services.tools.schemas import ExternalSource

        board = dict(tasks=[dict(locators=[dict(kind="workspace_file_search", file_id=key) for key in ("a", "b")])])
        source = ExternalSource("workspace_file_read", "workspace", "资料", "正文", metadata=dict(
            tool_key="workspace.files.read", file_id="b", revision_id="r", line_start=2, start_char=0,
            next_line=None, next_char=None, page_body_chars=2))
        self.assertEqual(missing_checks(board, []), ["T1"])
        self.assertEqual(missing_checks(board, [source]), [])
        row = board["tasks"][0]
        row["previous_reads"] = [dict(kind="workspace_file_read", file_id="b", revision_id="r",
                                      line_start=2, start_char=0)]
        row["locators"] = [dict(kind="workspace_file_search", file_id="a", revision_id="v")]
        self.assertEqual(missing_checks(board, [source]), ["T1"])
        row["locators"][0].update(file_id="b")
        self.assertEqual(missing_checks(board, [source]), ["T1"])
        row["locators"][0].update(revision_id="r")
        self.assertEqual(missing_checks(board, [source]), [])
