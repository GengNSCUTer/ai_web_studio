"""真实 Worker 验证选定库补查和显式委派，默认文件分工不接触知识正文。"""

import asyncio
from collections import defaultdict
import json
import os
from unittest.mock import patch

from app.api.routes.chat_runs import router
from app.models.chat_run import ChatRun
from app.models.knowledge import KnowledgeBase, KnowledgeDocument, KnowledgeChunk
from app.models.message import Message
from app.models.user_setting import UserSetting
from app.services.chat_handoff import available as handoff_available
from app.services.chat_provider_service import ChatStreamEvent
from app.services.chat_run_worker import ChatRunWorker
from app.services.knowledge_index_service import KnowledgeLexicalStore, RetrievalResult
from app.services.workspace_file_provenance import content_hash
from app.services.knowledge_retrieval_pipeline import KnowledgeRetrievalPipeline
from app.services.tools.selector import ToolCandidateSelector
from backend.tests import test_agent_team as team_unit, test_workspace_schedules as fixtures
from backend.tests.test_auto_agent import plan_call
from backend.tests.test_chat_runs import STOP


class TeamContextReads(fixtures.Fixture):
    database = team_unit.TeamGraph.database

    def setUp(self):
        super().setUp()
        self.client.app.include_router(router)
        self.enterContext(patch.dict(os.environ, AIWS_TEAM_MODE="1"))
        self.seen = defaultdict(list)
        self.drafts = []
        with self.sessions.begin() as db:
            db.add(UserSetting(user_id="owner", memory_enabled=False, default_model="test",
                               model_context_window=16384, max_tokens=1024, ollama_base_url="http://127.0.0.1:1"))
            base = KnowledgeBase(user_id="owner", name="专属私有库")
            db.add(base)
            db.flush()
            self.base = base.id
            doc = KnowledgeDocument(user_id="owner", knowledge_base_id=base.id, file_name="私有文档.md",
                                    storage_key="test", index_status="indexed")
            db.add(doc)
            db.flush()
            chunks = [KnowledgeChunk(user_id="owner", knowledge_base_id=base.id, document_id=doc.id,
                chunk_index=i, vector_id=i, content=body, content_hash=content_hash(body), char_count=len(body),
                token_estimate=10) for i, body in enumerate(("Redis私有片段", "Memcached补查片段"))]
            db.add_all(chunks)
        self.chunks = chunks

    async def complete_chat(self, **kwargs):
        body = json.loads(kwargs["messages"][-1]["content"])
        if "execution" not in body:
            return '{"supported":true}'
        name = body.get("member", {}).get("member", "parent")
        self.seen[name].append(body)
        turn = len(self.seen[name])
        decision = {"action": "finish"}
        if name == "parent":
            if self.only and turn == 1 and self.hostile:
                decision = team_unit.team(team_unit.delegate("x"))
            elif turn == (2 if self.hostile and self.only else 1):
                decision = {"action": "context", "resource": "knowledge", "focus": "Memcached"}
            elif turn == 2 and not self.only:
                decision = team_unit.team(team_unit.delegate("a", file_ids=["selected"]))
            elif turn == 3:
                decision = plan_call("workspace.files.read", {"file_id": "selected"})
        elif self.hostile and turn == 1:
            decision = {"action": "context", "resource": "knowledge", "focus": "工作区"}
        elif turn == (2 if self.hostile else 1):
            decision = plan_call("workspace.files.read", {"file_id": "selected"})
        return json.dumps(decision)

    async def stream_chat_events(self, **kwargs):
        self.drafts.append(kwargs)
        if self.revoke:
            with self.sessions.begin() as db:
                db.get(KnowledgeDocument, self.chunks[-1].document_id).document_version += 1
        yield ChatStreamEvent("answer_delta", "Redis[KB1]，Memcached[KB2]。")
        yield STOP

    def exercise(self, only, *, task=None, hostile=False, revoke=False):
        self.only, self.hostile, self.revoke = only, hostile, revoke
        task = task or ("仅用知识库" if only else "结合工作区文件和知识库") + "对比Redis和Memcached"
        reply = self.client.post("/chat/runs", json=dict(conversation_id="source", content=task,
            client_request_id="team-kb", tool_run_mode="auto", team_mode=True, knowledge_base_ids=[self.base]))
        self.assertEqual(reply.status_code, 202, reply.text)
        results = [[RetrievalResult(chunk, .9, {"document_version": 1})] for chunk in self.chunks]
        with patch.object(KnowledgeRetrievalPipeline, "_retrieve_async", side_effect=results) as retrieve, \
             patch("app.services.tools.planner.ChatProviderService", return_value=self):
            asyncio.run(ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: self).run_once())
        with self.sessions() as db:
            run = db.get(ChatRun, reply.json()["id"])
            self.assertFalse(handoff_available(run))
            if revoke:
                self.assertEqual((run.status, run.error_code), ("failed", "knowledge_scope_changed"))
                self.assertFalse(db.get(Message, run.assistant_message_id).content)
                return
            self.assertEqual(run.status, "succeeded", (run.error_code, list(self.seen)))
            progress = json.loads(run.tool_progress_json)
            sources = json.loads(db.get(Message, run.assistant_message_id).external_sources or "[]")
        self.assertEqual(retrieve.await_count, 2)
        self.assertEqual({s["citation_label"] for s in sources if s["source_type"] == "knowledge"}, {"[KB1]", "[KB2]"})
        self.assertEqual(progress["team_budget"]["used"]["tools"], 1 if only else 3)
        self.assertEqual(len(self.drafts), 1)
        for text in ("Redis私有片段", "Memcached补查片段"):
            self.assertIn(text, str(self.drafts))
            self.assertNotIn(text, str(progress))
        for body in self.seen["parent"]:
            self.assertEqual(set(body["context_resources"]), {"knowledge"})

    def test_only_knowledge_has_no_member_or_file_action(self):
        self.check_only()

    def test_only_knowledge_excludes_workspace(self):
        self.check_only("仅用知识库，不要读取工作区文件，对比Redis和Memcached")

    def test_only_selected_knowledge_excludes_workspace(self):
        self.check_only("Only use the selected knowledge base, do not read workspace files. Compare Redis and Memcached.")

    def test_only_selected_knowledge_without_explicit_file_ban(self):
        self.check_only("Only use the selected knowledge base. Compare Redis and Memcached.")

    def test_keep_mixed_file_and_artifact_requests(self):
        for task in ("只用知识库和工作区文件", "仅用知识库，不要读取工作区文件，生成报告文件",
                     "Only use the selected knowledge base and workspace files",
                     "Only use the selected knowledge base, do not read workspace files, export a report"):
            with self.subTest(task=task):
                self.assertFalse(ToolCandidateSelector._knowledge_only(task))

    def check_only(self, task=None):
        self.exercise(True, task=task)
        self.assertEqual(set(self.seen), {"parent"})
        for body in self.seen["parent"]:
            self.assertNotIn("team", body)
            self.assertFalse(body["tools"])
            self.assertNotIn("catalog", body)
        self.assertIn("Memcached补查片段", str(self.seen["parent"][-1]))

    def test_parent_rechecks_without_disclosing_knowledge_to_members(self):
        self.exercise(False)
        self.assertTrue(self.seen["a"])
        for key in ("context_resources", "context_reads", "context_coverage", "knowledge_retrieval", "Memcached"):
            self.assertNotIn(key, str(self.seen["a"]))
        for marker in (self.base, "Redis私有片段", "Memcached补查片段", "私有文档", "专属私有库"):
            self.assertNotIn(marker, str(self.seen))

    def test_rejects_member_context(self):
        self.exercise(False, hostile=True)
        self.assertEqual(len(self.seen["a"]), 3)
        self.assertNotIn("Memcached", str(self.seen["a"]))

    def test_rejects_delegation_when_only_knowledge_allowed(self):
        self.exercise(True, hostile=True)
        self.assertEqual(set(self.seen), {"parent"})
        self.assertTrue(all(not row["tools"] and "team" not in row for row in self.seen["parent"]))

    def test_revoke_knowledge_before_publication(self):
        self.exercise(False, revoke=True)

    def test_explicit_member_knowledge_and_parent_reread(self):
        self.member_knowledge()

    def test_member_document_revoked_after_read(self):
        self.member_knowledge(revoke=True)

    def test_member_knowledge_takeover_after_local_query(self):
        self.member_knowledge(takeover=True)

    def test_member_resource_revoked_between_claims(self):
        from app.services.agent_plugins import AgentPlugin
        from backend.tests.test_agent_plugins import installed

        events = []

        def restrict(event, value):
            if event.stage == "resources" and event.role == "member" and any(e.stage == "resume" for e in events):
                return frozenset()
            return value

        with installed(AgentPlugin("sample", "1", events.append, restrict)):
            self.member_knowledge(takeover=True, denied=True)
        self.assertEqual(sum(e.stage == "context_read" for e in events), 1)

    def test_parent_hidden_resource_cannot_be_delegated(self):
        from app.services.agent_plugins import AgentPlugin
        from backend.tests.test_agent_plugins import installed

        plugin = AgentPlugin("sample", "1", restrict=lambda e, v: frozenset() if e.stage == "resources" else v)
        with installed(plugin):
            self.member_knowledge(hidden=True)
        self.assertTrue(self.seen["parent"])
        self.assertTrue(all("context_resources" not in body for body in self.seen["parent"]))

    def member_knowledge(self, *, revoke=False, takeover=False, denied=False, hidden=False):
        from tempfile import TemporaryDirectory
        from app.services.agent_team import knowledge
        from app.services.agent_team.board import unseal

        self.revoke = False
        async def decide(**kwargs):
            body = json.loads(kwargs["messages"][-1]["content"])
            if "execution" not in body:
                return '{"supported":true}'
            name = body.get("member", {}).get("member", "parent")
            self.seen[name].append(body)
            turn = len(self.seen[name])
            if name == "parent" and turn == 1:
                return json.dumps(team_unit.team(dict(id="kb", member="kb", op="delegate",
                    goal="查明 Memcached 资料", resources=["knowledge"])))
            if name == "kb" and turn == 1:
                return json.dumps(dict(action="context", resource="knowledge", focus="Memcached"))
            if name == "kb" and turn == 2 and revoke:
                with self.sessions.begin() as db:
                    db.get(KnowledgeDocument, self.chunks[-1].document_id).document_version += 1
            if name == "parent" and turn == 2:
                return json.dumps(plan_call("workspace.files.read", {"file_id": "selected"}))
            return '{"action":"finish"}'

        self.complete_chat = decide
        reply = self.client.post("/chat/runs", json=dict(conversation_id="source",
            content="结合工作区文件和知识库对比Redis和Memcached", client_request_id="member-kb",
            tool_run_mode="auto", team_mode=True, knowledge_base_ids=[self.base]))
        self.assertEqual(reply.status_code, 202, reply.text)
        root = self.enterContext(TemporaryDirectory())
        store = KnowledgeLexicalStore(index_root=root)
        store.rebuild(knowledge_base_id=self.base, chunks=self.chunks)
        first = [RetrievalResult(self.chunks[0], .9, {"document_version": 1})]
        from app.services.agent_team.member import Member
        original = Member.authorize
        async def stop(member, **kwargs):
            outcome = await original(member, **kwargs)
            if member.history and kwargs.get("checkpoint"):
                raise asyncio.CancelledError()
            return outcome

        with patch.object(store, "search", wraps=store.search) as local, \
             patch.object(knowledge, "KnowledgeLexicalStore", return_value=store), \
             patch.object(KnowledgeRetrievalPipeline, "_retrieve_async", side_effect=[first, first]) as retrieve, \
             patch("app.services.tools.planner.ChatProviderService", return_value=self):
            if takeover:
                with patch.object(Member, "authorize", stop):
                    asyncio.run(ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: self).run_once())
            asyncio.run(ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: self).run_once())
        self.assertEqual(retrieve.await_count, 2 if takeover else 1)
        self.assertEqual(local.call_count, 0 if hidden else 1)
        with self.sessions() as db:
            run = db.get(ChatRun, reply.json()["id"])
            progress = json.loads(run.tool_progress_json)
            if denied or hidden:
                self.assertEqual(run.status, "succeeded", run.error_code)
                self.assertNotIn("Memcached补查片段", str((self.seen, self.drafts)))
                self.assertEqual(len(self.seen["kb"]), 0 if hidden else 1)
                if denied:
                    self.assertEqual(progress["team"]["tasks"][0]["reason"], "access_denied")
                else:
                    self.assertNotIn("team", progress)
                return
            self.assertEqual(len(self.seen["kb"]), 2, (run.error_code, self.seen.keys(), progress.get("team")))
            self.assertNotIn("Memcached补查片段", str(self.seen["kb"][0]))
            self.assertIn("Memcached补查片段", str(self.seen["kb"][1]))
            self.assertNotIn("Redis私有片段", str(self.seen["kb"]))
            self.assertNotIn(self.base, str(self.seen))
            self.assertNotIn("Memcached补查片段", str(self.seen["parent"]))
            self.assertNotIn("Memcached补查片段", str(progress))
            if revoke:
                self.assertEqual(progress["team"]["tasks"][0]["reason"], "access_denied")
                self.assertNotIn("Memcached补查片段", str(self.drafts))
                return
            self.assertEqual(run.status, "succeeded", run.error_code)
            self.assertEqual(progress["team"]["tasks"][0]["status"], "completed")
            self.assertEqual(progress["team_budget"]["used"]["tools"], 3)
            self.assertIn("Memcached补查片段", str(self.drafts))
            self.assertEqual(self.seen["parent"][1]["team"]["tasks"][0]["locators"],
                             [{"kind": "knowledge_chunk", "retained": True}])
            receipt = unseal(run.id, progress["team_receipt"])
            self.assertEqual(receipt["sessions"], {})
            sources = json.loads(db.get(Message, run.assistant_message_id).external_sources or "[]")
            self.assertEqual([s["citation_label"] for s in sources if s["source_type"] == "knowledge"],
                             ["[KB1]", "[KB2]"])
