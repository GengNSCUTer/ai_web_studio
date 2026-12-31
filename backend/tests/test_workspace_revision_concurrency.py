"""并行首次读取工作区文件时，基线必须唯一，事务仍由调用者控制。"""

from concurrent.futures import ThreadPoolExecutor
import os
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models.agent_runtime import FileRevision
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.services.workspace_file_provenance import content_hash, ensure_current_revision
from backend.tests import test_workspace_schedules as schedules


def before_revision_insert(db, callback):
    # 两个独立连接在首次查询结束、数据库尚未执行插入时同步，不依赖线程调度速度。
    @event.listens_for(db.connection(), "before_cursor_execute")
    def before_insert(connection, cursor, statement, parameters, context, many):
        if context.isinsert and context.compiled.statement.table.name == FileRevision.__tablename__:
            callback()


class RevisionCases:
    def setUp(self):
        engine = self.database()
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(engine, autoflush=False)
        with self.sessions.begin() as db:
            db.add(User(id="u"))
            db.flush()
            db.add(Project(id="p", user_id="u", name="资料"))
            db.flush()
            db.add(ProjectFile(id="f", project_id="p", user_id="u", kind="text",
                               file_name="资料.md", storage_key="f", parsed_text="原稿"))

    def test_two_first_readers_share_one_revision_and_keep_transactions(self):
        ready = Barrier(2, timeout=15)

        def read(marker):
            with self.sessions.begin() as db:
                file = db.get(ProjectFile, "f")
                before_revision_insert(db, ready.wait)
                revision = ensure_current_revision(db=db, project_file=file)
                db.add(User(id=marker))
                db.flush()
                return revision.id

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(read, ("left", "right"))
        with self.sessions() as db:
            revision = db.scalars(select(FileRevision)).one()
            self.assertEqual((first, second), (revision.id, revision.id))
            self.assertEqual((revision.revision_number, revision.parsed_text, revision.content_hash),
                             (1, "原稿", content_hash("原稿")))
            self.assertEqual(set(db.scalars(select(User.id))), {"u", "left", "right"})

    def test_changed_file_rejects_stale_reader_without_rolling_back_its_transaction(self):
        def replace():
            with self.sessions.begin() as writer:
                file = writer.get(ProjectFile, "f")
                file.parsed_text = "新稿"
                ensure_current_revision(db=writer, project_file=file)

        with self.sessions.begin() as reader:
            file = reader.get(ProjectFile, "f")
            before_revision_insert(reader, replace)
            with self.assertRaises(ValueError):
                ensure_current_revision(db=reader, project_file=file)
            reader.add(User(id="continued"))
        with self.sessions() as db:
            revision = db.scalars(select(FileRevision)).one()
            self.assertEqual((revision.revision_number, revision.parsed_text), (1, "新稿"))
            self.assertEqual(db.get(ProjectFile, "f").parsed_text, "新稿")
            self.assertIsNotNone(db.get(User, "continued"))

    def test_baseline_obeys_outer_rollback(self):
        with self.sessions() as db:
            file = db.get(ProjectFile, "f")
            file.parsed_text = "未提交"
            revision = ensure_current_revision(db=db, project_file=file)
            self.assertEqual(revision.parsed_text, "未提交")
            db.rollback()
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(FileRevision)))
            self.assertEqual(db.get(ProjectFile, "f").parsed_text, "原稿")


class SQLiteRevisionTests(RevisionCases, unittest.TestCase):
    def database(self):
        root = self.enterContext(TemporaryDirectory())
        engine = create_engine(f"sqlite:///{root}/revisions.db", connect_args={"timeout": 15})
        Base.metadata.create_all(engine)
        return engine


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需要隔离 PostgreSQL")
class PostgresRevisionTests(RevisionCases, unittest.TestCase):
    database = schedules.PostgresScheduleTests.database
