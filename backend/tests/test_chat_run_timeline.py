"""用真实运行及隔离数据库验证只读的轨迹投影。"""

from datetime import datetime
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from sqlalchemy import delete, text

from app.api.routes.chat_runs import router
from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.conversation import Conversation
from app.models.project import Project
from app.services.chat_run_service import ChatRunService
from backend.tests import test_auto_agent as auto
from backend.tests import test_chat_runs as chat
from backend.tests import test_workspace_schedules as unit


class AutoTimelineTest(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    fixture = auto.AutoAgentTest.fixture
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    run_agent = auto.AutoAgentTest.run_agent
    client = chat.ChatRunTest.client

    async def test_real_read_then_removed_prompt_evidence_reaches_timeline(self):
        from app.services.chat_context_assembly_service import ChatContextAssemblyService
        from app.services.context_governance_service import ContextGovernanceService
        from app.services.tools.task_spec import build_task_spec
        from backend.tests.test_final_completion import prompt

        rid, claim, store = self.fixture()
        query = "请读取工作区文件 notes.txt 的内容，不联网。"
        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}), {"action": "finish"})
        result = await self.run_agent(store, model, query)
        self.assertIn("短事务", result.context_text)
        # 工具执行时确实读过资料，最终请求中却没有保留它；不能沿用早先核验通过的结论。
        service = ContextGovernanceService()
        assembly = SimpleNamespace(external_context_result=result, runtime=SimpleNamespace(governance_service=service),
            governed_context=service.govern_messages(prompt([]).messages), conversation=SimpleNamespace(id="c"),
            assistant_id="a", assistant_generation_id="g", skill_context=None, tool_run_mode="quick_chat")
        owner = SimpleNamespace(user_id="u", tool_trace_repo=Mock())
        spec = build_task_spec(query=query)
        ChatContextAssemblyService._recheck_final_completion(owner, assembly, spec)
        self.assertFalse(any(e.payload.get("stage") == "final" for e in result.tool_events))
        assembly.tool_run_mode = "auto"
        ChatContextAssemblyService._recheck_final_completion(owner, assembly, spec)
        self.assertTrue(self.call("append", claim, [event.to_public_dict() for event in result.tool_events]))
        with self.client() as client:
            response = client.get(f"/api/chat/runs/{rid}/timeline")
        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertTrue(any(item["type"] == "observed" and item["goal_steps_verified"] == 1 for item in items))
        final, = [item for item in items if item["type"] == "final"]
        self.assertEqual(final["goal_steps"], [{"kind": "resource", "status": "unverified"}])
        self.assertEqual(final["goal_steps_verified"], 0)
        self.assertNotIn("notes.txt", response.text)
        self.assertNotIn("短事务", response.text)

    async def test_repaired_plan_and_tool_result_reach_timeline_once(self):
        rid, claim, store = self.fixture()
        model = auto.ScriptedModel('{"action":"call","arguments":"private-broken',
            auto.plan_call("workspace.files.read", {"file_id": "f"}, "private-call-id"), {"action": "finish"})
        result = await self.run_agent(store, model, "请读取工作区文件 notes.txt 的内容，不联网。")
        self.assertIn("短事务", result.context_text)
        # 规划修正直接写入运行日志，工具结果与 Worker 一样经 append 落库。
        self.assertTrue(self.call("append", claim, [event.to_public_dict() for event in result.tool_events]))
        with self.client() as client:
            url = f"/api/chat/runs/{rid}/timeline"
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(client.get(url).json(), response.json())
        items = response.json()["items"]
        self.assertEqual([(item["type"], item["round"], item["reason"]) for item in items
                          if item["type"].startswith("repair_")],
                         [("repair_scheduled", 1, "invalid_json"), ("repair_repaired", 1, "invalid_json")])
        kinds = [item["type"] for item in items]
        self.assertLess(kinds.index("repair_repaired"), kinds.index("tool_succeeded"))
        self.assertEqual((kinds.count("tool_succeeded"), store.attempts_used(), len(model.calls)), (1, 1, 3))
        for private in ("private-broken", "private-call-id", "workspace.files.read", "file_id", "notes.txt", "短事务"):
            self.assertNotIn(private, response.text)


class TimelineTests(unit.Fixture):
    database = unit.ScheduleTests.database

    def setUp(self):
        super().setUp()
        self.client.app.include_router(router)
        run = self.client.post("/chat/runs", json={"conversation_id": "source", "content": "私有问题",
                                                "client_request_id": "timeline"})
        self.assertEqual(run.status_code, 202, run.text)
        self.key = run.json()["id"]
        self.path = f"/chat/runs/{self.key}/timeline"

    def append(self, *events):
        with self.sessions.begin() as db:
            run = db.get(ChatRun, self.key)
            service = ChatRunService(db)
            for event in events:
                service._event(run, event)
            return run.event_sequence

    def page(self, **params):
        response = self.client.get(self.path, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_planning_busy_retry_exposes_only_round_and_does_not_label_final_generation(self):
        event = dict(type="provider_retry", reason="provider_busy", round=3, arguments="private",
                     delay_seconds=0.4, error="private")
        self.append(dict(event, stage="planning"), event, dict(event, stage="planning", round=True))
        data = self.page()
        retries = [row for row in data["items"] if row["type"] == "retry_busy"]
        self.assertEqual([row.get("round") for row in retries], [3, None, None])
        self.assertNotIn("private", str(data))
        self.assertNotIn("delay_seconds", str(data))

    def test_team_snapshot_does_not_expose_members_or_imply_final_verification(self):
        event = dict(type="tool_agent_progress", stage="decided", private="private")
        board = dict(tasks=[dict(status="completed", member="private", recheck_read_count=2),
                            dict(status="running", goal="private", pending_verify_count=3)],
                     work_counts=dict(in_progress=2, completed=1))
        self.append(dict(event, action="team"), dict(type="team_board", team_board=board),
                    dict(event, action="context", limit_reason="stagnant_rounds"),
                    dict(type="team_board", team_board=dict(board, work_counts=dict(in_progress=True, completed=8))),
                    dict(type="team_board", team_board=dict(tasks=[dict(status="private")])),
                    dict(type="run_status", status="failed", error_code="team_budget_exhausted"),
                    dict(type="run_status", status="failed", error_code="agent_policy_denied"))
        items = self.page()["items"]
        self.assertNotIn("private", str(items))
        self.assertEqual([r["action"] for r in items if "action" in r], ["team", "context"])
        first, legacy = [r for r in items if r["type"] == "team_board"]
        self.assertEqual((first["team_total"], first["team_completed"], first["team_running"]), (2, 1, 1))
        self.assertEqual((first["work_claimed"], first["work_checked"]), (2, 1))
        self.assertEqual((first["pending_verify_count"], first["recheck_read_count"]), (3, 2))
        self.assertNotIn("goal_steps_verified", first)
        self.assertNotIn("work_checked", legacy)
        self.assertEqual([r["error_code"] for r in items if "error_code" in r],
                         ["team_budget_exhausted", "agent_policy_denied"])
        self.assertIn("stagnant_rounds", str(items))

    def test_owner_conversation_and_workspace_are_all_required(self):
        self.uid = "other"
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.uid = "owner"
        for model, key, field, value in ((Conversation, "source", "user_id", "other"),
                                         (Project, "p", "user_id", "other"),
                                         (Conversation, "source", "project_id", None)):
            with self.sessions.begin() as db:
                row = db.get(model, key)
                previous = getattr(row, field)
                setattr(row, field, value)
            self.assertEqual(self.client.get(self.path).status_code, 404)
            with self.sessions.begin() as db:
                setattr(db.get(model, key), field, previous)
        with self.sessions.begin() as db:
            db.get(Conversation, "source").project_id = db.get(ChatRun, self.key).project_id = None
        self.assertEqual(self.page()["items"][0]["type"], "queued")

    def test_scope_and_tool_failures_keep_only_public_codes(self):
        codes = ["knowledge_scope_changed", "tool_state_unavailable", "private-path"]
        self.append(*(dict(type="run_status", status="failed", error_code=code) for code in codes))
        failures = [item for item in self.page()["items"] if item["type"] == "failed"]
        self.assertEqual([item.get("error_code") for item in failures], [*codes[:2], None])

    def test_only_whitelisted_counts_and_states_survive(self):
        private = "私有问题/secret-path"
        events = [
            dict(type="tool_agent_progress", stage="decided", action="inspect", round=1, compactions=2, observed_sources=-1),
            dict(type="tool_call_end", status="success", elapsed_ms=122, sources_count=0),
            dict(type="tool_call_error", elapsed_ms=False, sources_count=-1),
            dict(type="tool_agent_progress", stage="observed", round=1, tool_calls=2),
            dict(type="tool_agent_plan_repair", status="scheduled", reason="invalid_arguments", round=2),
            dict(type="tool_agent_plan_repair", status="repaired", reason="invalid_json"),
            dict(type="tool_agent_plan_repair", status="exhausted", reason="invalid_plan"),
            dict(type="run_status", status="waiting_tool"),
            dict(type="run_status", status="queued", reason="tool_wait_resolved", recovery_attempt=1),
            dict(type="run_status", status="queued", recovery_attempt=2),
            dict(type="run_phase", phase="generate"), dict(type="provider_retry", reason="empty_response"),
            dict(type="provider_usage", input_tokens=30, cached_input_tokens=0, output_tokens=True,
                 cache_creation_input_tokens=2**45),
            dict(type="provider_retry", reason="provider_busy"), dict(type="run_phase", phase="review"),
            dict(type="run_status", status="failed", error_code="provider_empty_response"),
            dict(type="run_status", status="interrupted"),
            dict(type="tool_agent_plan_repair", status="scheduled"), dict(type="provider_retry"),
            dict(type="run_status", status=[private]), dict(type=[private]), dict(type="run_snapshot", run={"body": private}),
            dict(type="provider_usage", input_tokens="300"), dict(type="tool_confirmation_required"),
            dict(type="unknown", payload={"type": "tool_call_error"}),
        ]
        tail = self.append(*[dict(reason=private, text=private, approval=private, arguments=private,
                                  tool_key=private, api_key=private, error_code=private) | event for event in events])
        data = self.page()
        self.assertNotIn("私有", str(data))
        self.assertEqual(data, self.page())
        self.assertEqual(data["last_event_id"], tail)
        self.assertIsNone(data["next_after"])
        items = data["items"]
        self.assertEqual([item["type"] for item in items], [
            "queued", "decided", "tool_succeeded", "tool_call_error", "observed", "repair_scheduled",
            "repair_repaired", "repair_exhausted", "waiting_tool", "resumed", "requeued", "generate",
            "retry_empty", "provider_usage", "retry_busy", "review", "failed", "interrupted"])
        for seq, item in enumerate(items, 1):
            self.assertEqual(item.pop("sequence"), seq)
            self.assertIsNotNone(datetime.fromisoformat(item.pop("created_at")).tzinfo)
        self.assertEqual(items[1], dict(type="decided", action="inspect", round=1, compactions=2))
        self.assertEqual(items[2], dict(type="tool_succeeded", elapsed_ms=122, sources_count=0))
        self.assertEqual(items[3], dict(type="tool_call_error"))
        self.assertEqual(items[13], dict(type="provider_usage", input_tokens=30, cached_input_tokens=0))
        self.assertEqual(items[-2]["error_code"], "provider_empty_response")
        self.assertEqual(items[-1], dict(type="interrupted"))

    def test_delta_filter_pagination_pruning_and_new_events(self):
        self.append(*[dict(type=kind, text='{"type":"tool_call_error"}')
                      for kind in ("answer_delta", "reasoning_delta") * 300],
                    dict(type="run_phase", phase="generate"), dict(type="tool_result_reused"))
        first = self.page(limit=2)
        self.assertEqual([item["sequence"] for item in first["items"]], [1, 602])
        self.assertEqual(first["next_after"], 602)
        self.append(dict(type="run_status", status="succeeded"))
        for through in (603, 604):
            with self.sessions.begin() as db:
                db.execute(delete(ChatRunEvent).where(ChatRunEvent.run_id == self.key,
                                                      ChatRunEvent.sequence <= through))
                db.get(ChatRun, self.key).events_pruned_through = through
            page = self.page(after=602)
            self.assertEqual(page["pruned_through"], through)
            self.assertEqual([item["sequence"] for item in page["items"]], [604] if through == 603 else [])
            self.assertIsNone(page["next_after"])
        for query in ("limit=0", "limit=51", "after=-1", "after=999999999999"):
            self.assertEqual(self.client.get(self.path + "?" + query).status_code, 422)
        self.assertEqual(self.client.get(self.path + "?after=605").status_code, 400)

    def test_goal_snapshots_can_regress_after_final_evidence_selection(self):
        goals = [{"kind": "resource", "status": "verified", "path": "private-name"},
                 {"kind": "approval", "status": "unverified", "anchor": "private-anchor"}]
        complete = [{"kind": step["kind"], "status": "verified"} for step in goals]
        self.append(dict(type="tool_agent_progress", stage="observed", goal_steps=goals,
                         replan_reason="missing_evidence", round=1),
                    dict(type="tool_agent_progress", stage="resolved", goal_steps=complete, round=2),
                    dict(type="tool_task_completion", assessment_stage="after_final_prompt_governance",
                         goal_steps=complete, missing=["private-target"], status="complete"),
                    dict(type="tool_agent_progress", stage="final", goal_steps=goals, replan_reason="duplicate"),
                    dict(type="run_status", status="succeeded"))
        first = self.page(limit=3)
        last = self.page(after=first["next_after"])
        self.assertNotIn("private", str([first, last]))
        observed, resolved = first["items"][1:]
        self.assertEqual(observed["replan_reason"], "missing_evidence")
        self.assertEqual((resolved["type"], resolved["goal_steps_verified"]), ("resolved", 2))
        final, terminal = last["items"]
        self.assertEqual((final["type"], final["goal_steps_verified"]), ("final", 1))
        self.assertNotIn("replan_reason", final)
        self.assertEqual(final["goal_steps"], [{"kind": row["kind"], "status": row["status"]} for row in goals])
        self.assertEqual(terminal["type"], "succeeded")
        self.assertNotIn("goal_steps", terminal)

    def test_goal_projection_is_bounded_and_never_promotes_an_incomplete_snapshot(self):
        good = {"kind": "resource", "status": "verified"}
        base = dict(type="tool_agent_progress", stage="decided", replan_reason=["private"])
        self.append(base, dict(type="tool_task_completion", status="complete"),
                    dict(type="tool_task_completion", assessment_stage="private", goal_steps=[good]),
                    dict(type="provider_usage", output_tokens=5, goal_steps=[good], replan_reason="duplicate"),
                    *[dict(base, goal_steps=value) for value in (
                        "private", [None], [good, dict(good, kind="private")], [dict(good, status=["verified"])],
                        [good] * 25)],
                    dict(base, goal_steps=[good], goal_steps_total=True),
                    dict(base, goal_steps=[good], goal_steps_verified=0),
                    dict(base, goal_steps=[good] * 24, goal_steps_total=26, goal_steps_verified=27),
                    dict(base, goal_steps=[good] * 24, goal_steps_total=26, goal_steps_verified=25),
                    dict(base, goal_steps=[]))
        items = self.page()["items"]
        self.assertNotIn("private", str(items))
        self.assertFalse(any("goal_steps" in item or "replan_reason" in item for item in items[:-2]))
        self.assertEqual(len(items[-2]["goal_steps"]), 24)
        self.assertEqual((items[-2]["goal_steps_total"], items[-2]["goal_steps_verified"]), (26, 25))
        self.assertEqual(items[-1]["goal_steps"], [])

    def test_corrupt_or_unknown_window_advances(self):
        self.append(*[dict(type="unknown") for _ in range(150)],
                    dict(type="tool_call_error", secret="x" * 9000), dict(type="run_status", status="cancelled"))
        with self.sessions.begin() as db:
            db.execute(text("UPDATE chat_run_events SET event_json='{' WHERE sequence=2"))
            if db.bind.dialect.name == "sqlite":
                db.execute(text("UPDATE chat_run_events SET event_json=x'ff' WHERE sequence=3"))
                db.execute(text("UPDATE chat_run_events SET created_at='bad-date' WHERE sequence=1"))
        first = self.page(after=0 if self.sessions.kw["bind"].dialect.name == "sqlite" else 1)
        self.assertEqual(first["items"], [])
        self.assertGreater(first["next_after"], 1)
        second = self.page(after=first["next_after"])
        self.assertEqual([item["type"] for item in second["items"]], ["cancelled"])
        self.assertIsNone(second["next_after"])


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class PostgresTimelineTests(TimelineTests):
    database = unit.PostgresScheduleTests.database

    def test_session_time_zone_does_not_shift_recorded_timestamp(self):
        from app.services.chat_run_timeline import timeline
        with self.sessions.begin() as db:
            db.execute(text("SET LOCAL TIME ZONE 'Asia/Shanghai'"))
            db.execute(text("UPDATE chat_run_events SET created_at='2026-01-01 00:05:08+08' WHERE sequence=1"))
            first = timeline(db, self.key, self.uid, 0, 1)["items"][0]
            self.assertEqual(first["created_at"], "2025-12-31T16:05:08+00:00")
