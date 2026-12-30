"""历史成果发现和复用不能绕过类型、租户、时效、原来源授权。"""

import asyncio
from datetime import timedelta
import json
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from backend.tests import agent_graph_fixtures as graph_fixture
from app.models.agent_runtime import AgentRun
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.services.agent_artifact_store import AgentArtifactStore, ArtifactStoreError
from app.services.runtime_lease import utcnow
from app.services.langgraph_store import transaction_store
from app.services.tools.catalog import ToolCatalog
from app.services.tools.providers.agent_artifacts import AgentArtifactToolProvider
from app.services.tools.schemas import PlannedToolCall, ToolExecutionFeedbackError, tool_execution_snapshot
from backend.tests import test_agent_artifact_tools as unit


class AgentArtifactStoreTest(unittest.TestCase):
    setUp = unit.AgentArtifactToolProviderTest.setUp
    tearDown = unit.AgentArtifactToolProviderTest.tearDown

    def artifact(self, *, kind="tool_result", preview="Redis可靠投递调研报告", payload=None, project_id=None):
        run = AgentRun(user_id=self.user_id, project_id=project_id or self.project_id,
            runtime_kind="document_workflow" if kind.startswith("document_") else "durable_tool_workflow",
            status="succeeded", input_json="{}",
            planner_state_json=json.dumps({"tool_snapshots": {"workspace.files.list":
                tool_execution_snapshot(ToolCatalog().get("workspace.files.list"))}}),
            idempotency_key="store-test:"+str(uuid4()))
        self.db.add(run)
        self.db.flush()
        step = graph_fixture.seed_archived_call(run, sequence=1, call_id="read", tool_key="workspace.files.list",
            arguments_json="{}", arguments_hash="a"*64, status="succeeded")

        self.db.flush()
        artifact = AgentArtifactStore(self.db).create(run=run, step=step, artifact_type=kind, preview=preview,
            content_json=json.dumps(payload or {"result": preview}, ensure_ascii=False))
        self.db.commit()
        return run, step, artifact

    def provider(self, project_id=None):
        return AgentArtifactToolProvider(db=self.db, user_id=self.user_id, project_id=project_id or self.project_id)

    def invoke(self, key="list", **arguments):
        return asyncio.run(self.provider().run(call=PlannedToolCall("test", "agent.artifacts."+key,
            "agent_runtime", "agent_artifact", "test", 1, "test", arguments=arguments)))

    def test_query_finds_relevant_old_artifact_without_step_id(self):
        _, _, target = self.artifact()
        self.artifact(preview="高德天气查询记录")
        sources, metadata = self.invoke(query="Redis投递报告", semantic=False)
        ids = [a["artifact_id"] for a in sources[0].metadata["raw"]["artifacts"]]
        self.assertEqual(ids, [target.id])
        self.assertEqual(metadata["retrieval"], "bounded_local_query_and_recency")

    def test_internal_snapshots_cannot_be_discovered_or_read(self):
        for kind in ["chat_tool_result", "chat_generation_partial"]:
            with self.subTest(kind=kind):
                _, _, artifact = self.artifact(kind=kind)
                sources, _ = self.invoke()
                self.assertEqual(sources[0].metadata["raw"]["artifacts"], [])
                with self.assertRaises(ToolExecutionFeedbackError):
                    self.invoke("read", artifact_id=artifact.id)

    def test_other_project_cannot_be_read_even_if_owned_by_same_user(self):
        other = Project(user_id=self.user_id, name="另一个工作区")
        self.db.add(other)
        self.db.commit()
        _, _, artifact = self.artifact(project_id=other.id)
        with self.assertRaises(ToolExecutionFeedbackError):
            self.invoke("read", artifact_id=artifact.id)

    def update_stored_value(self, artifact, **values):
        with transaction_store(self.db) as store:
            store.put(artifact.item.namespace, artifact.id, {**artifact.item.value, **values}, index=False)
        self.db.commit()

    def test_expired_or_revoked_result_is_not_reused(self):
        run, _, artifact = self.artifact()
        original = AgentArtifactStore.get
        with patch.object(AgentArtifactStore, "get", autospec=True) as get:
            def expired(store, *args, **kwargs):
                item = original(store, *args, **kwargs)
                if item:
                    item.item.created_at = utcnow() - timedelta(days=8)
                return item
            get.side_effect = expired
            self.assertFalse(AgentArtifactStore(self.db).reusable(run, artifact))
            self.assertTrue(AgentArtifactStore(self.db).reusable(run, artifact, max_age_hours=720))
        self.update_stored_value(artifact, state="revoked")
        with self.assertRaises(ToolExecutionFeedbackError):
            self.invoke("read", artifact_id=artifact.id, max_age_hours=720)

    def test_tampering_is_rejected_in_list_and_read(self):
        _, _, artifact = self.artifact()
        self.update_stored_value(artifact, payload='{"result":"changed"}')
        self.assertEqual(self.invoke()[0][0].metadata["raw"]["artifacts"], [])
        with self.assertRaises(ToolExecutionFeedbackError):
            self.invoke("read", artifact_id=artifact.id)

    def test_deleted_or_modified_source_file_invalidates_reuse(self):
        import hashlib
        file = ProjectFile(user_id=self.user_id, project_id=self.project_id, file_name="note.md", kind="text",
            storage_key="test", parsed_text="版本一")
        self.db.add(file)
        self.db.commit()
        run, _, artifact = self.artifact(payload={"sources": [{"metadata": {"file_id": file.id,
            "content_hash": hashlib.sha256("版本一".encode()).hexdigest()}}]})
        self.assertTrue(AgentArtifactStore(self.db).reusable(run, artifact))
        file.parsed_text = "版本二"
        self.db.commit()
        self.assertFalse(AgentArtifactStore(self.db).reusable(run, artifact))
        self.db.delete(file)
        self.db.commit()
        with self.assertRaises(ToolExecutionFeedbackError):
            self.invoke("read", artifact_id=artifact.id)

    def test_invalid_json_is_not_persisted(self):
        run, step, _ = self.artifact()
        with self.assertRaises(ArtifactStoreError):
            AgentArtifactStore(self.db).create(run=run, step=step, artifact_type="tool_result", content_json='{"x":NaN}')

    def test_semantic_rank_can_find_different_wording_with_no_keyword_hit(self):
        _, _, artifact = self.artifact(preview="耐久消息的可靠发送与失败处理")
        with patch("app.services.artifact_semantic_ranker.ArtifactSemanticRanker.rank",
            new=AsyncMock(return_value=({artifact.id:.9}, "online_semantic_and_local_terms"))):
            sources, metadata = self.invoke(query="Outbox Redis投递", semantic=True)
        self.assertEqual(sources[0].metadata["raw"]["artifacts"][0]["artifact_id"], artifact.id)
        self.assertEqual(metadata["retrieval"], "online_semantic_and_local_terms")

    def test_business_read_strips_audit_events_and_marks_snapshot(self):
        _, _, artifact = self.artifact(payload={"result": "有效业务结果", "events": [{"type":"private_trace"}]})
        sources, _ = self.invoke("read", artifact_id=artifact.id)
        self.assertNotIn("private_trace", sources[0].display_text)
        self.assertIn("有效业务结果", sources[0].display_text)
        self.assertTrue(sources[0].metadata["historical_snapshot"])

    def test_artifact_pages_reconstruct_visible_body(self):
        body = {"result": "事实" * 130 + "末尾标记"}
        _, _, artifact = self.artifact(payload={**body, "events": ["内部事件"]})
        first, page = self.invoke("read", artifact_id=artifact.id, max_chars=200)
        self.assertEqual(page["next_offset"], 200)
        second, last = self.invoke("read", artifact_id=artifact.id, offset=page["next_offset"], max_chars=200)
        self.assertIsNone(last["next_offset"])
        self.assertEqual(json.loads(first[0].display_text + second[0].display_text), body)

    def test_upstream_revocation_propagates_to_derived_artifact(self):
        _, _, upstream = self.artifact()
        run, _, derived = self.artifact(payload={"sources":[{"metadata":{"artifact_id":upstream.id}}]})
        self.assertTrue(AgentArtifactStore(self.db).reusable(run, derived))
        self.update_stored_value(upstream, state="revoked")
        self.assertFalse(AgentArtifactStore(self.db).reusable(run, derived))

    def test_document_draft_inherits_evidence_lifecycle(self):
        run, evidence_step, evidence = self.artifact(kind="document_evidence", payload={"sources": []})
        run.runtime_kind = "document_workflow"
        draft_step = graph_fixture.seed_archived_call(run, sequence=2, call_id="draft", tool_key="document.draft",
            arguments_json="{}", arguments_hash="b"*64, status="succeeded")

        self.db.flush()
        draft = AgentArtifactStore(self.db).create(run=run, step=draft_step, artifact_type="document_draft",
            content_json='{"text":"已生成的报告"}')
        self.db.commit()
        self.assertTrue(AgentArtifactStore(self.db).reusable(run, draft))
        # 文档隐式依赖同Run的取证产物，不能因未显式携带artifact_id而漏掉撤销和过期。
        for state in ("revoked", "expired", "archived"):
            with self.subTest(state=state):
                self.update_stored_value(evidence, state=state)
                self.assertFalse(AgentArtifactStore(self.db).reusable(run, draft))
        self.update_stored_value(evidence, state="stored")
        state = json.loads(run.planner_state_json)
        next(entry for entry in state["legacy_calls"] if entry["id"] == evidence_step.id)["status"] = "failed"
        run.planner_state_json = json.dumps(state)
        self.db.commit()
        self.assertFalse(AgentArtifactStore(self.db).reusable(run, draft))

    def test_semantic_flag_cannot_silently_send_previews_outside_user_intent(self):
        from app.services.tools.executor import ToolExecutor
        from app.services.tools.catalog import ToolCatalog
        self.artifact()

        def lookup(task):
            executor = ToolExecutor(db=self.db, user_id=self.user_id, project_id=self.project_id,
                catalog=ToolCatalog(db=self.db, user_id=self.user_id, project_id=self.project_id),
                original_task=task)
            call = PlannedToolCall("test", "agent.artifacts.list", "agent_runtime", "agent_artifact",
                                   "test", 1, "test", arguments={"query": "报告", "semantic": True})
            return asyncio.run(executor.execute(call))[0]

        with patch("app.services.artifact_semantic_ranker.ArtifactSemanticRanker.rank", new_callable=AsyncMock) as rank:
            for task in ("只在本地查找以前的报告，不要联网", "不要使用在线语义查找", "别用在线向量查找",
                         "请勿使用在线 embedding", "禁止使用 online semantic", "Do not use online semantic search",
                         "Don't use online semantic search", "Don’t use online embedding", "Don＇t use online embedding"):
                with self.subTest(task=task):
                    self.assertEqual(lookup(task).status, "skipped")
                    rank.assert_not_called()
            rank.return_value = ({}, "mock")
            lookup("请使用在线语义查找以前的报告")
            rank.assert_awaited_once()

    def test_cross_user_project_and_missing_knowledge_source_are_rejected(self):
        from app.models.user import User
        other = User(email="other-artifact@test.invalid")
        self.db.add(other)
        self.db.flush()
        project = Project(user_id=other.id, name="别人的项目")
        self.db.add(project)
        self.db.commit()
        run, _, artifact = self.artifact(project_id=project.id)
        self.assertFalse(AgentArtifactStore(self.db).reusable(run, artifact))
        run, _, artifact = self.artifact(payload={"sources":[{"metadata":{"chunk_id":"missing-chunk"}}]})
        self.assertFalse(AgentArtifactStore(self.db).reusable(run, artifact))

    def test_planner_observation_contains_real_artifact_id_for_followup_read(self):
        from app.services.tools.observation_projection import PlannerObservationProjection
        from app.services.tools.catalog import ToolCatalog
        _, _, artifact = self.artifact()
        sources, _ = self.invoke()
        sources[0].metadata["tool_key"] = "agent.artifacts.list"
        catalog = ToolCatalog(db=self.db, user_id=self.user_id, project_id=self.project_id)
        observations = PlannerObservationProjection.project_sources(round_index=1, sources=sources,
            definition_resolver=catalog.get_or_none)
        self.assertEqual(observations[0]["metadata"]["artifact_id"], artifact.id)
