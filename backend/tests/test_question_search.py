"""在隔离数据库验证工作区内本人问题的可见性和分页。"""

import unittest
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.api.deps import get_current_user, get_db
from app.api.routes.conversations import router
from app.core.database import Base
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import PersonalHandoff, PersonalTask
from app.models.project import Project
from app.models.user import User


class QuestionSearchTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.db.add_all([User(id="u"), User(id="v")])
        for project, owner in (("p", "u"), ("other", "u"), ("foreign", "v")):
            self.db.add(Project(id=project, user_id=owner, name=project))
        for key, project, owner in (("c", "p", "u"), ("d", "other", "u"), ("e", "foreign", "v"),
                                    ("bad", "p", "v"), ("bad2", "foreign", "u")):
            self.db.add(Conversation(id=key, project_id=project, user_id=owner, model_name="test"))
        self.db.commit()
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: User(id="u")
        app.dependency_overrides[get_db] = lambda: self.db
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def add(self, key, conversation="c", text="资料%_", role="user", **kwargs):
        self.db.add(Message(id=key, role=role, content=text, conversation_id=conversation,
                            created_at=datetime(2026, 1, 1, microsecond=123456, tzinfo=timezone.utc), **kwargs))

    def search(self, **kwargs):
        return self.client.post("/conversations/search-questions", json={"project_id": "p", "keyword": "资料%_", **kwargs})

    def test_only_own_completed_questions_and_literal_match(self):
        for key in ("d", "e", "bad", "bad2"):
            self.add(key, key)
        self.add("import", origin="personal_history")
        self.add("scheduled", origin="schedule")
        self.add("assistant", role="assistant")
        self.add("system", role="system")
        self.add("pending", status="streaming")
        self.add("hidden", text="资料ab", reasoning_content="资料%_")
        self.add("hit", text="甲" * 120 + "资料%_" + "乙" * 120, reasoning_content="不可见")
        self.db.commit()
        response = self.search()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("不可见", response.text)
        self.assertEqual([item["message_id"] for item in response.json()["items"]], ["hit"])
        self.assertEqual(response.json()["items"][0]["excerpt"], "…" + "甲" * 40 + "资料%_" + "乙" * 40 + "…")
        for project in ("foreign", "missing"):
            self.assertEqual(self.search(project_id=project).status_code, 404)
        for keyword in ("  ", "a" * 81, "a\x00"):
            self.assertEqual(self.search(keyword=keyword).status_code, 422)
        self.assertEqual(self.search(user_id="v").status_code, 422)
        self.assertEqual(self.search(cursor={"message_id": "a\x00", "created_at": "2026-01-01T00:00:00Z"}).status_code, 422)

    def test_plan_conversations_excluded_even_with_ordinary_origin(self):
        stamp = datetime(2026, 1, 1, 12, 30, 1, 123456, tzinfo=timezone.utc)
        for key in ("scheduled", "returned"):
            self.db.add(Conversation(id=key, project_id="p", user_id="u", model_name="test"))
            self.add(key, key)
        self.db.add(PersonalTask(id="plan", user_id="u", title="计划", key="plan", project_id="p",
            scheduler="workspace", conversation_id="scheduled", source_conversation_id="c", goal="检查",
            updated_at=stamp, created_at=stamp, timezone="UTC", schedule="manual", file_ids=[], urls=[],
            notify_feishu=False))
        self.db.flush()
        self.db.add(PersonalHandoff(task_id="plan", user_id="u", conversation_id="returned", original_scope={},
            original_progress="", original_status="active", original_updated_at=stamp, transferred_at=stamp))
        self.add("ordinary")
        self.db.commit()
        self.assertEqual([row["message_id"] for row in self.search().json()["items"]], ["ordinary"])

    def test_sparse_and_dense_pages_share_timestamp_and_survive_deleted_anchor(self):
        for index in range(212):
            self.add(f"{index:04d}", text="无关" if index >= 12 else "资料%_")
        self.db.commit()
        page = self.search().json()
        self.assertEqual(page["items"], [])
        self.db.delete(self.db.get(Message, page["next_cursor"]["message_id"]))
        self.db.commit()
        self.assertEqual(page["next_cursor"]["created_at"], "2026-01-01T00:00:00.123456Z")
        page["next_cursor"]["created_at"] = "2026-01-01T08:00:00.123456+08:00"
        first = self.search(cursor=page["next_cursor"]).json()
        self.assertEqual(len(first["items"]), 10)
        last = self.search(cursor=first["next_cursor"]).json()
        self.assertIsNone(last["next_cursor"])
        self.assertEqual([row["message_id"] for row in first["items"] + last["items"]],
                         [f"{index:04d}" for index in reversed(range(12))])
