"""离线验证两个独立聊天任务间的只读续办，文件执行和检查点均使用生产链路。"""

import json
import os
import unittest
from unittest.mock import patch

import httpx

from fastapi import HTTPException
from sqlalchemy import select

from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.models.user import User
from app.schemas.message import ChatStreamRequest
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_run_service import ChatRunService
from app.services.chat_tool_runtime import ChatToolPersistence, current_tool_persistence
from app.services.external_context_service import ExternalContextService
from app.services.research_scope import current_scope
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import ToolPlan
from backend.tests.test_auto_agent import ScriptedModel, plan_call
from backend.tests import test_chat_runs as runs, test_chat_tool_recovery as recovery
from backend.tests import test_chat_tool_recovery_postgres as postgres

GOAL = "比较 notes.txt 和 next.txt 的内容"
CONFIRM = {"client_request_id": "continue-1", "confirmed": True}


class Planner:
    def __init__(self, call):
        self.call = call
        self.inputs = []

    async def plan(self, **kwargs):
        self.inputs.append(list(kwargs["observations"]))
        calls = [self.call] if len(self.inputs) == 1 else []
        return ToolPlan("plan", "agent_json", True, bool(calls), calls, agent_action="call" if calls else "finish")


class HandoffTest(unittest.IsolatedAsyncioTestCase):
    setUp = runs.ChatRunTest.setUp
    tearDown = runs.ChatRunTest.tearDown
    call = runs.ChatRunTest.call
    client = runs.ChatRunTest.client
    tool = recovery.ChatToolRecoveryTest.tool

    async def graph(self, claim, planner, goal=GOAL):
        persistence = ChatToolPersistence(self.sessions, claim)
        persistence.verify()
        token = current_tool_persistence.set(persistence)
        try:
            with self.sessions() as db:
                run = db.get(ChatRun, claim.run_id)
                service = ExternalContextService(db=db, user_id=self.uid, project_id="p",
                    conversation_id=run.conversation_id, assistant_message_id=run.assistant_message_id,
                    planner=planner, run_policy=resolve_tool_run_policy("auto"))
                service.executor.research_scope = current_scope(db, self.uid, "p", run.assistant_message_id)
                return await service.build_context(query=goal, enabled=True, max_chars=4000, allow_external=False)
        finally:
            current_tool_persistence.reset(token)

    async def fixture(self, uid="u", goal=GOAL, *, team=False):
        self.uid = uid
        with self.sessions() as db:
            db.add(Project(id="p", user_id=self.uid, name="测试"))
            db.flush()
            db.add(Conversation(id="c", project_id="p", user_id=self.uid, model_name="test", system_prompt="旧系统内容"))
            for key, name in (("f", "notes.txt"), ("g", "next.txt"), ("z", "private.txt")):
                db.add(ProjectFile(id=key, user_id=self.uid, project_id="p", kind="text", mime_type="text/plain",
                    file_name=name, storage_key="tests/" + name, parsed_text="资料正文仅供核对 " + key))
            db.commit()
            run = ChatRunService(db).create(user=db.get(User, self.uid), request_id="source",
                payload=ChatStreamRequest(content=goal, conversation_id="c", tool_run_mode="auto", team_mode=team))
            self.source_id, self.assistant_id = run.id, run.assistant_message_id
        self.url = "/api/chat/runs/" + self.source_id + "/handoff"
        claim = self.call("claim_next", "A")
        await self.graph(claim, Planner(self.tool("first")), goal)
        self.assertTrue(self.call("finish", claim, status="cancelled"))

    @patch.dict(os.environ, AIWS_TEAM_MODE="1", AIWS_PERSONAL_USER_ID="u")
    async def test_team_handoff_keeps_only_verified_parent_reads(self):
        await self.fixture(team=True)
        with self.sessions.begin() as db:
            source = db.get(ChatRun, self.source_id)
            progress = json.loads(source.tool_progress_json)
            progress["team"] = dict(version=1, tasks=[dict(id="T1", member="M1", status="completed",
                reason="", depends_on=[], attempt=1, evidence_count=1)])
            progress["team_private"] = "成员私有内容"
            source.tool_progress_json = json.dumps(progress)
        client = self.client()
        self.assertEqual(client.get(self.url).json()["files"], [{"id": "f", "name": "notes.txt"}])
        new = client.post(self.url, json=CONFIRM).json()
        self.assertFalse(new["team_mode"])
        self.assertIsNone(new["team_board"])
        with self.sessions.begin() as db:
            run = db.get(ChatRun, new["id"])
            self.assertNotIn("team", run.request_json)
            self.assertNotIn("成员私有内容", run.request_json)
            scope = current_scope(db, self.uid, "p", run.assistant_message_id)
            self.assertTrue(scope.handoff_id)
            self.assertFalse(scope.allows("workspace.files.list"))
            self.assertFalse(scope.arguments_ok("workspace.files.read", {"file_id": "z"}, {}))
            source = db.get(ChatRun, self.source_id)
            progress.pop("handoff_reads")
            source.tool_progress_json = json.dumps(progress)
        self.assertEqual(client.get(self.url).status_code, 409)

    async def test_two_sessions(self):
        await self.fixture()
        client = self.client()
        self.assertEqual(self.client("v").get(self.url).status_code, 404)
        preview = client.get(self.url)
        self.assertEqual(preview.json(), {"goal": GOAL, "files": [{"id": "f", "name": "notes.txt"}],
                                          "pending_files": [{"id": "g", "name": "next.txt"}], "project_id": "p"})
        for value in (False, 1, "true"):
            self.assertEqual(client.post(self.url, json={**CONFIRM, "confirmed": value}).status_code, 422)
        started = client.post(self.url, json=CONFIRM)
        self.assertEqual(started.status_code, 202, started.text)
        new = started.json()
        self.assertEqual(new["id"], client.post(self.url, json=CONFIRM).json()["id"])
        self.assertTrue(client.get(self.url.removesuffix("/handoff")).json()["handoff_available"])
        self.assertFalse(new["handoff_available"])
        self.assertNotEqual(new["conversation_id"], "c")
        with self.sessions() as db:
            self.assertEqual(len(list(db.scalars(select(Conversation)))), 2)
            conversation = db.get(Conversation, new["conversation_id"])
            self.assertEqual((conversation.project_id, conversation.system_prompt), ("p", None))
            source = db.get(ChatRun, self.source_id)
            self.assertNotIn("资料正文", source.tool_progress_json)
            run = db.get(ChatRun, new["id"])
            self.assertNotIn("资料正文", run.request_json)
            scope = current_scope(db, "u", "p", run.assistant_message_id)
            for key in ("workspace.files.propose_edit", "web.exa.search", "workspace.files.list"):
                self.assertFalse(scope.allows(key))
            self.assertFalse(scope.arguments_ok("workspace.files.read", {"file_id": "z"}, {}))
        second = self.tool("second")
        second.arguments["file_id"] = "g"
        planner = Planner(second)
        claim = self.call("claim_next", "B")
        result = await self.graph(claim, planner)
        self.assertIn("资料正文仅供核对 f", str(planner.inputs[0]))
        self.assertIn("next.txt", str(planner.inputs[0]))
        self.assertEqual({s.metadata["file_id"] for s in result.sources}, {"f", "g"})
        self.assertTrue(self.call("finish", claim, status="succeeded", content="核对完成"))
        self.assertEqual(client.get(f'/api/chat/runs/{new["id"]}/handoff').status_code, 409)

    async def test_handoff_rechecks_documents_beyond_old_total_in_safe_batches(self):
        from types import SimpleNamespace
        from app.services.chat_handoff import _spec, Handoff
        from app.services.tools.catalog import ToolCatalog

        documents = {f"id{i}": f"note{i}.txt" for i in range(53)}
        query = "请读取并比较以下文件：" + "、".join(documents.values())
        run = SimpleNamespace(source="chat", project_id="p", schedule_id=None, branch_requests=None,
            request_json=json.dumps(dict(kind="new", payload=dict(content=query, tool_run_mode="auto"))))
        self.assertEqual(len(_spec(run).required_files), len(documents))
        reads = {key: f"rev{key}" for key in documents}
        handoff = Handoff("source", "p", query, documents, reads)
        catalog, policy = ToolCatalog(), resolve_tool_run_policy("auto")
        actual = {}
        index = 1
        while plan := handoff.plan(catalog, policy, index):
            self.assertLessEqual(len(plan.calls), policy.max_calls_per_plan)
            self.assertTrue(all(call.tool_key == "workspace.files.read" for call in plan.calls))
            actual.update((call.arguments["file_id"], call.arguments["expected_revision_id"]) for call in plan.calls)
            index += 1
        self.assertEqual(actual, reads)

    async def test_excluded_file_cannot_become_pending_or_a_handoff_target(self):
        goal = "读取 notes.txt，不要读取工作区文件 file_id=z"
        await self.fixture(goal=goal)
        client = self.client()
        self.assertEqual(client.get(self.url).json(), {"goal": goal, "project_id": "p",
            "files": [{"id": "f", "name": "notes.txt"}], "pending_files": []})
        started = client.post(self.url, json=CONFIRM).json()
        with self.sessions() as db:
            run = db.get(ChatRun, started["id"])
            self.assertEqual(json.loads(run.request_json)["handoff"]["documents"], ["f"])
            scope = current_scope(db, self.uid, "p", run.assistant_message_id)
            self.assertFalse(scope.arguments_ok("workspace.files.read", {"file_id": "z"}, {}))

    async def test_worker_uses_current_evidence_and_restricted_scope(self):
        await self.fixture()
        with self.sessions() as db:
            runs.ChatRunTest.offline_settings(db, 32000, 2048)
            db.commit()
        rid = self.client().post(self.url, json=CONFIRM).json()["id"]
        final = []

        class Provider:
            async def stream_chat_events(self, **kwargs):
                final.append(kwargs["messages"])
                yield runs.ChatStreamEvent("answer_delta", "核对完成 [T1] [T2]")
                yield runs.STOP


        planner = ScriptedModel(plan_call("workspace.files.read", {"file_id": "g"}), {"action": "finish"})
        with (patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("禁止联网")),
              patch("app.services.tools.planner.ChatProviderService", return_value=planner),
              patch("app.services.skill_catalog.SkillCatalog.match_installed", side_effect=AssertionError("禁止技能")),
              patch("app.services.external_context_service.ToolSemanticRetriever", return_value=None)):
            await ChatRunWorker(session_factory=self.sessions, provider_factory=Provider).run_once()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual(run.status, "succeeded", run.error_code)
            self.assertEqual(len(json.loads(run.sources_json)), 2)
        first = planner.requests[0]
        self.assertIn("资料正文仅供核对 f", str(first["execution"]))
        self.assertIn("next.txt", str(first))
        self.assertEqual([t["tool_key"] for t in first["tools"]], ["workspace.files.read"])
        self.assertNotIn("旧系统内容", str(planner.requests) + str(final))
        self.assertNotIn("仅使用内部材料", str(planner.requests) + str(final))
        for key in ("f", "g"):
            self.assertIn("资料正文仅供核对 " + key, str(final))

    async def test_revocation_and_generation(self):
        await self.fixture()
        client = self.client()
        with self.sessions() as db:
            deny = WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False)
            db.add(deny)
            db.commit()
            self.assertEqual(client.post(self.url, json=CONFIRM).status_code, 409)
            db.delete(deny)
            db.get(ProjectFile, "f").parsed_text = "新版本"
            db.commit()
            self.assertEqual(client.get(self.url).status_code, 409)
            db.get(ProjectFile, "f").parsed_text = "资料正文仅供核对 f"
            db.commit()
            self.assertEqual(client.get(self.url).status_code, 200)
            db.get(Message, self.assistant_id).generation_id = "regenerated"
            db.commit()
            self.assertEqual(client.post(self.url, json=CONFIRM).status_code, 409)

    async def test_ambiguous_name_and_changed_workspace(self):
        await self.fixture()
        client = self.client()
        self.assertEqual(client.get(self.url).status_code, 200)
        with self.sessions() as db:
            db.get(ProjectFile, "z").file_name = "next.txt"
            db.commit()
            self.assertEqual(client.post(self.url, json=CONFIRM).status_code, 409)
            db.get(ProjectFile, "z").file_name = "private.txt"
            db.get(Conversation, "c").project_id = None
            db.commit()
            self.assertEqual(client.get(self.url).status_code, 404)
            self.assertEqual(len(list(db.scalars(select(Conversation)))), 1)

    async def test_worker_rejects_revocation_after_queue(self):
        await self.fixture()
        rid = self.client().post(self.url, json=CONFIRM).json()["id"]
        with self.sessions() as db:
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
            db.commit()
        with patch("app.services.tools.planner.ChatProviderService") as provider:
            await ChatRunWorker(session_factory=self.sessions, provider_factory=provider).run_once()
            provider.assert_not_called()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual(run.status, "failed")
            self.assertEqual(json.loads(run.sources_json), [])

    async def test_missing_scope_is_not_a_general_auto_run(self):
        await self.fixture()
        self.client().post(self.url, json=CONFIRM)
        planner = Planner(self.tool("unexpected"))
        with patch("app.services.research_scope.current_scope", return_value=None):
            with self.assertRaises(ValueError):
                await self.graph(self.call("claim_next", "B"), planner)
        self.assertFalse(planner.inputs)

    async def test_five_reads_rechecked_in_two_batches(self):
        goal = "比较 " + " 和 ".join(f"doc{i}.txt" for i in range(6))
        self.uid = "u"
        with self.sessions() as db:
            db.add(Project(id="p", user_id="u", name="测试"))
            db.flush()
            db.add(Conversation(id="c", project_id="p", user_id="u", model_name="test"))
            for i in range(6):
                db.add(ProjectFile(id=str(i), user_id="u", project_id="p", kind="text", mime_type="text/plain",
                    file_name=f"doc{i}.txt", storage_key=f"tests/{i}", parsed_text=f"材料内容 {i}"))
            db.commit()
            run = ChatRunService(db).create(user=db.get(User, "u"), request_id="batch",
                payload=ChatStreamRequest(content=goal, conversation_id="c", tool_run_mode="auto"))
            url = f"/api/chat/runs/{run.id}/handoff"

        calls = [self.tool(f"read{i}") for i in range(6)]
        for i, call in enumerate(calls):
            call.arguments["file_id"] = str(i)
        source = Planner(calls[0])
        # 第三次提前结束会触发一次缺项纠正，第四次结束必须停止。
        batches = [calls[:4], calls[4:5], [], []]

        async def plan(**kwargs):
            batch = batches.pop(0)
            return ToolPlan("batch", "agent_json", True, bool(batch), batch, agent_action="call" if batch else "finish")

        source.plan = plan
        claim = self.call("claim_next", "A")
        await self.graph(claim, source, goal)
        self.assertFalse(batches)
        self.assertTrue(self.call("finish", claim, status="cancelled"))
        client = self.client()
        self.assertEqual(len(client.get(url).json()["files"]), 5)
        started = client.post(url, json=CONFIRM).json()
        planner = Planner(calls[-1])
        claim = self.call("claim_next", "B")
        result = await self.graph(claim, planner, goal)
        self.assertEqual(len(result.sources), 6)
        self.assertEqual(len([s for s in planner.inputs[0] if s["source_type"] == "workspace_file_read"]), 5)
        self.assertTrue(self.call("finish", claim, status="cancelled"))
        next_url = f'/api/chat/runs/{started["id"]}/handoff'
        self.assertEqual(len(client.get(next_url).json()["files"]), 6)
        self.assertEqual(client.post(next_url, json=CONFIRM).status_code, 409)
        again = client.post(next_url, json={**CONFIRM, "client_request_id": "next"}).json()
        with self.sessions() as db:
            ref = json.loads(db.get(ChatRun, again["id"]).request_json)["handoff"]
            self.assertEqual(ref["source_id"], started["id"])

    async def test_delete_after_queue(self):
        await self.fixture()
        self.assertEqual(self.client().post(self.url, json=CONFIRM).status_code, 202)
        with self.sessions() as db:
            db.delete(db.get(ChatRun, self.source_id))
            db.commit()
        with self.assertRaises(HTTPException):
            await self.graph(self.call("claim_next", "B"), Planner(self.tool("unexpected")))


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离的 PostgreSQL")
class HandoffPostgresTest(HandoffTest):
    setUpClass = classmethod(postgres.ChatToolRecoveryPostgresTest.setUpClass.__func__)
    tearDownClass = classmethod(postgres.ChatToolRecoveryPostgresTest.tearDownClass.__func__)
    setUp = postgres.ChatToolRecoveryPostgresTest.setUp
    tearDown = postgres.ChatToolRecoveryPostgresTest.tearDown
