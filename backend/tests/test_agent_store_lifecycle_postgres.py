"""校验真实 PostgreSQL Store 的归属清理、文件回收和分页。"""

from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.core.migrations import upgrade_database
from app.models.agent_runtime import AgentRun, FileRevision
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.knowledge import KnowledgeBase, KnowledgeDocument
from app.models.message import Message
from app.models.plugin import SandboxJob, SandboxSession, SandboxWorkspaceFile
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.repositories.conversation_repo import ConversationRepository
from app.repositories.project_repo import ProjectRepository
from app.services.agent_artifact_store import AgentArtifactStore
from app.services.conversation_service import ConversationService
from app.services.langgraph_store import transaction_store
from app.services.runtime_lease import utcnow
from app.services.workspace_artifact_delivery import (
    cleanup_private_exports, confirm_export_cleanup_reservation, publish_private_file, reserve_export_cleanup,
    store_workspace_artifact, write_private_file,
)
from backend.tests import test_migrations_postgres
from scripts.collect_orphan_chat_exports import scan


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class AgentStoreLifecyclePostgresTest(unittest.TestCase):
    def setUp(self):
        test_migrations_postgres.MigrationPostgresTest.setUp(self)
        self.addCleanup(test_migrations_postgres.MigrationPostgresTest.tearDown, self)
        upgrade_database(self.engine)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.uploads = Path(temp.name)
        with self.sessions.begin() as db:
            db.add_all([User(id="owner", email="owner@example.test"), User(id="owner-extra", email="other@example.test")])
            db.flush()
            db.add_all([Project(id="test-project", user_id="owner", name="测试"),
                        Project(id="neighbor", user_id="owner-extra", name="边界")])

    def make_chat(self, db, *, project_id="test-project"):
        conversation = Conversation(user_id="owner", model_name="test", project_id=project_id)
        db.add(conversation)
        db.flush()
        generation = str(uuid4())
        question = Message(conversation_id=conversation.id, role="user", content="导出", status="done", sequence=1)
        answer = Message(conversation_id=conversation.id, role="assistant", content="已导出", status="done", sequence=2,
                         generation_id=generation)
        db.add_all([question, answer])
        db.flush()
        chat = ChatRun(user_id="owner", conversation_id=conversation.id, project_id=project_id, request_json="{}",
            client_request_id=generation, generation_id=generation, status="succeeded", user_message_id=question.id,
            assistant_message_id=answer.id, max_output_tokens=200, queued_expires_at=utcnow())
        db.add(chat)
        db.flush()
        operation = SimpleNamespace(id=str(uuid4()), chat_run_id=chat.id)
        key = write_private_file(self.uploads, ("owner", "chat_exports", chat.id), operation.id, "报告.md", b"sample")
        artifact = AgentArtifactStore(db).create(run=chat, step=operation, artifact_type="rendered_file",
            content_json=json.dumps({"storage_key": key}))
        return chat, artifact, key

    def make_background(self, db, *, project_id="test-project", conversation_id=None):
        run = AgentRun(user_id="owner", project_id=project_id, conversation_id=conversation_id,
            status="succeeded", runtime_kind="durable_tool_workflow", idempotency_key=str(uuid4()))
        db.add(run)
        db.flush()
        step = SimpleNamespace(id=str(uuid4()), run_id=run.id)
        artifact = AgentArtifactStore(db).create(run=run, step=step, artifact_type="tool_result", content_json="{}")
        return run, artifact

    def test_project_file_cleanup_respects_shared_knowledge_reference_and_rollback(self):
        with self.sessions.begin() as db:
            item = store_workspace_artifact(db, upload_dir=self.uploads, delivery_id="sandbox/formal",
                user_id="owner", project_id="test-project", file_name="sample.md", mime_type="text/markdown",
                text="项目原件", data=b"sample")
            db.add(KnowledgeBase(id="test-library", user_id="owner", name="知识库"))
            db.flush()
            db.add(KnowledgeDocument(id="test-document", knowledge_base_id="test-library", user_id="owner",
                file_name=item.file_name, storage_key=item.storage_key))
        with self.sessions() as db:
            orphan = publish_private_file(db, self.uploads, ("owner", "project_documents", "test-project"),
                                          "rollback.md", b"uncommitted")
            db.rollback()
            db.delete(db.get(ProjectFile, item.id))
            db.commit()
            db.execute(text("UPDATE aiws_graph.export_cleanup SET available_at=now()"))
            db.commit()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 2)
            self.assertFalse((self.uploads / orphan).exists())
            self.assertTrue((self.uploads / item.storage_key).exists())
            db.delete(db.get(KnowledgeDocument, "test-document"))
            db.commit()
            db.execute(text("UPDATE aiws_graph.export_cleanup SET available_at=now()"))
            db.commit()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 1)
        self.assertFalse((self.uploads / item.storage_key).exists())

    def test_expired_sandbox_worker_cannot_steal_next_command_or_reap_live_container(self):
        from app.schemas.plugins import SandboxCodePreviewCreate
        from app.services.sandbox_service import SandboxService
        from scripts.run_sandbox_worker import LeaseLost, SandboxWorker

        policy = SimpleNamespace(image="reviewed-image")
        old, new, another = [SandboxWorker(policy, sessions=self.sessions) for _ in range(3)]
        old.heartbeat("ready")
        with self.sessions() as db:
            service = SandboxService(db)
            first = service.submit_execution("owner", SandboxCodePreviewCreate(project_id="test-project", code="pass", task_session=True).execution_request())
            first = service.confirm("owner", first["id"])
            second = service.submit_execution("owner", SandboxCodePreviewCreate(project_id="test-project", code="pass",
                session_id=first["session_id"]).execution_request())
        claim = old.claim()
        old.extend(claim[0], claim[1], ("old-container", "old-command"))
        with self.sessions.begin() as db:
            db.get(SandboxJob, claim[0]).lease_expires_at = utcnow() - timedelta(seconds=1)
        gate = Barrier(2)

        def compete(worker):
            gate.wait()
            return worker, worker.claim()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(compete, (new, another)))
        [(winner, recovered)] = [(worker, result) for worker, result in outcomes if result is not None]
        self.assertEqual((recovered[0], recovered[-1]), (first["id"], "old-command"))
        self.assertFalse(old.should_stop("old-container", first["id"], first["session_id"]))
        with self.assertRaises(LeaseLost):
            old.finish(claim[0], claim[1], error="stale")
        winner.finish(recovered[0], recovered[1], {"stdout": "", "artifacts": [], "workspace": {}})
        next_claim = winner.claim()
        self.assertEqual((next_claim[0], next_claim[4]), (second["id"], "old-container"))
        winner.extend(next_claim[0], next_claim[1], ("old-container", "next-command"))
        with self.sessions() as db:
            SandboxService(db).cancel("owner", second["id"])
        self.assertTrue(old.should_stop("old-container", first["id"], first["session_id"]))
        with self.sessions() as db:
            SandboxService(db).submit_execution("owner", SandboxCodePreviewCreate(project_id="test-project", code="pass", session_id=first["session_id"]).execution_request())
        replacement = winner.claim()
        self.assertIsNone(replacement[4])
        winner.extend(replacement[0], replacement[1], ("replacement-container", "new-command"))
        self.assertEqual(winner.failed_remote(next_claim[0], next_claim[1]), "old-container")
        self.assertFalse(old.should_stop("replacement-container", replacement[0], first["session_id"]))

    def test_binary_revision_retains_old_managed_body_until_project_delete(self):
        with self.sessions.begin() as db:
            file = store_workspace_artifact(db, upload_dir=self.uploads, delivery_id="versioned",
                user_id="owner", project_id="test-project", file_name="sample.pdf", mime_type="application/pdf",
                text=None, data=b"older")
            old_key = file.storage_key
            db.add(FileRevision(project_file_id=file.id, revision_number=1, content_hash=sha256(b"").hexdigest(),
                parsed_text="", binary_storage_key=old_key, binary_digest=sha256(b"older").hexdigest(), binary_size=5))
            file.storage_key = publish_private_file(db, self.uploads, ("owner", "project_documents", "test-project"),
                                                   file.file_name, b"newer")
        with self.sessions() as db:
            db.execute(text("UPDATE aiws_graph.export_cleanup SET available_at=now()"))
            db.commit()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 1)
            self.assertEqual((self.uploads / old_key).read_bytes(), b"older")
            repo = ProjectRepository(db)
            repo.delete(repo.get_by_user("test-project", "owner"))
            db.execute(text("UPDATE aiws_graph.export_cleanup SET available_at=now()"))
            db.commit()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 2)
        self.assertFalse((self.uploads / old_key).exists())

    def test_project_deletion_cascades_to_private_sandbox_files(self):
        with self.sessions.begin() as db:
            sandbox = SandboxSession(user_id="owner", project_id="test-project", authorization_json="{}",
                last_used_at=utcnow(), expires_at=utcnow() + timedelta(hours=1))
            db.add(sandbox)
            db.flush()
            key = publish_private_file(db, self.uploads, ("_sandbox_workspace", "owner", sandbox.id),
                                       "snapshot.bin", b"sample")
            db.add(SandboxWorkspaceFile(session_id=sandbox.id, path="sample.md",
                digest=sha256(b"sample").hexdigest(), storage_key=key, size_bytes=6))
        self.assertTrue((self.uploads / key).exists())
        with self.sessions() as db:
            project_repo = ProjectRepository(db)
            project_repo.delete(project_repo.get_by_user("test-project", "owner"))
            self.assertIsNone(db.get(SandboxSession, sandbox.id))
            self.assertIsNone(db.get(SandboxWorkspaceFile, (sandbox.id, "sample.md")))
            db.execute(text("UPDATE aiws_graph.export_cleanup SET available_at=now()"))
            db.commit()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 1)
        self.assertFalse((self.uploads / key).exists())

    def test_project_conversation_and_run_deletion_cleanup_after_commit(self):
        with self.sessions.begin() as db:
            chat_a, result_a, file_a = self.make_chat(db)
            chat_b, result_b, file_b = self.make_chat(db)
            direct, result_c, file_c = self.make_chat(db, project_id=None)
            run_a, background_a = self.make_background(db, conversation_id=chat_a.conversation_id)
            run_b, background_b = self.make_background(db)
        with self.sessions() as db:
            # 单独删除 Run 后回滚，Store 和文件都保留。
            db.delete(db.get(ChatRun, direct.id))
            db.flush()
            self.assertIsNone(AgentArtifactStore(db).get("owner", result_c.id))
            db.rollback()
            self.assertTrue((self.uploads / file_c).is_file())
            self.assertIsNotNone(AgentArtifactStore(db).get("owner", result_c.id))
            self.assertTrue(ConversationService(ConversationRepository(db), ProjectRepository(db))
                            .delete_conversation(chat_a.conversation_id, "owner"))
            self.assertIsNone(db.get(AgentRun, run_a.id))
            project_repo = ProjectRepository(db)
            project_repo.delete(project_repo.get_by_user("test-project", "owner"))
            self.assertIsNone(db.get(AgentRun, run_b.id))
            self.assertIsNotNone(db.get(Conversation, chat_b.conversation_id))
            store = AgentArtifactStore(db)
            for result in (result_a, result_b, background_a, background_b):
                self.assertIsNone(store.get("owner", result.id))
            self.assertIsNotNone(store.get("owner", result_c.id))
            self.assertEqual(cleanup_private_exports(db, self.uploads), 2)
            self.assertFalse((self.uploads / file_a).exists())
            self.assertFalse((self.uploads / file_b).exists())
            self.assertTrue((self.uploads / file_c).exists())
            db.delete(db.get(ChatRun, direct.id))
            db.commit()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 1)
            self.assertFalse((self.uploads / file_c).exists())

    def test_private_result_delete_and_rollback_file_write_are_recoverable(self):
        with self.sessions.begin() as db:
            chat, artifact, key = self.make_chat(db)
        with self.sessions.begin() as db, transaction_store(db) as native:
            native.delete(artifact.item.namespace, artifact.id)
        with self.sessions() as db:
            self.assertEqual(cleanup_private_exports(db, self.uploads), 1)
            self.assertFalse((self.uploads / key).exists())
            orphan = f"owner/chat_exports/{chat.id}/artifact-incomplete.md"
            reserve_export_cleanup(db, orphan)
            db.commit()
            confirm_export_cleanup_reservation(db, orphan)
            write_private_file(self.uploads, ("owner", "chat_exports", chat.id), "incomplete", "测试.md", b"sample",
                               recoverable=True)
            path = self.uploads / orphan
            staged = path.with_name(f".{path.name}.tmp")
            staged.write_bytes(b"partial")
            db.rollback()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 0)
            db.execute(text("UPDATE aiws_graph.export_cleanup SET available_at=now() WHERE storage_key=:key"), {"key": orphan})
            db.commit()
            self.assertEqual(cleanup_private_exports(db, self.uploads), 1)
            self.assertFalse(path.exists())
            self.assertFalse(staged.exists())

    def test_completed_account_delete_clears_only_its_namespace(self):
        with self.sessions.begin() as db, transaction_store(db) as store:
            store.put(("agent-results", "owner", "global"), "legacy", {"kind": "tool_result", "owner_type": "agent"})
            store.put(("agent-results", "owner-extra", "neighbor"), "survives", {"kind": "tool_result", "owner_type": "agent"})
        with self.sessions.begin() as db:
            db.execute(text("DELETE FROM projects WHERE id='test-project'"))
            db.execute(text("DELETE FROM users WHERE id='owner'"))
        with self.sessions() as db, transaction_store(db) as store:
            self.assertIsNone(store.get(("agent-results", "owner", "global"), "legacy"))
            self.assertIsNotNone(store.get(("agent-results", "owner-extra", "neighbor"), "survives"))

    def test_legacy_untracked_file_can_be_queued_without_touching_current_result(self):
        with self.sessions.begin() as db:
            chat, _, live = self.make_chat(db)
            lost = write_private_file(self.uploads, ("owner", "chat_exports", chat.id), "untracked", "报告.md", b"legacy")
        temp = f"owner/chat_exports/{chat.id}/.artifact.a1b2c3d4"
        (self.uploads / temp).write_bytes(b"partial")
        old = (utcnow() - timedelta(days=2)).timestamp()
        for key in (live, lost, temp):
            os.utime(self.uploads / key, (old, old))
        with self.sessions.begin() as db:
            cutoff = utcnow().timestamp() - 86400
            self.assertEqual(scan(db, self.uploads, cutoff=cutoff), {"orphan_candidates": 2, "queued": 0})
            self.assertEqual(scan(db, self.uploads, cutoff=cutoff, apply=True), {"orphan_candidates": 2, "queued": 2})
        with self.sessions() as db:
            self.assertEqual(cleanup_private_exports(db, self.uploads), 2)
        self.assertTrue((self.uploads / live).exists())
        self.assertFalse((self.uploads / lost).exists())
        self.assertFalse((self.uploads / temp).exists())

    def test_pagination_after_256_and_global_scope_have_no_duplicates_or_gaps(self):
        with self.sessions.begin() as db:
            run, _ = self.make_background(db)
            _, foreign = self.make_background(db, project_id=None)
            db.execute(text("""INSERT INTO aiws_graph.store(prefix,key,value,created_at,updated_at)
                SELECT 'agent-results.owner.test-project', 'bulk-'||g, jsonb_build_object(
                'id','bulk-'||g,'owner',cast(:run as text),'owner_type','agent','kind','tool_result','payload','{}'),
                now(),now() FROM generate_series(1,330) g"""), {"run": run.id})
        with self.sessions() as db:
            store = AgentArtifactStore(db)
            run = db.get(AgentRun, run.id)
            items = store.for_run(run)
            self.assertEqual(len(items), 331)
            self.assertEqual(store.count_background_results("owner"), 332)
            first = store.for_run(run, limit=256)
            last = first[-1]
            self.assertEqual(first + store.for_run(run, after=(last.created_at, last.id)), items)
            visible = [item.id for item, _ in store.visible("owner", "test-project", limit=8)]
            self.assertEqual(visible, [item.id for item in reversed(items[-8:])])
            self.assertNotIn(foreign.id, visible)
            self.assertEqual(store.visible("owner-extra", "test-project", limit=100), [])
