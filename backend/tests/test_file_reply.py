"""已核验追问的本地文件标识定位边界。"""

from dataclasses import replace
from types import SimpleNamespace
import unittest

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.models.project_file import ProjectFile
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.catalog import ToolCatalog
from app.services.tools.file_reply import FILE_FIELD, READ, complete_reply_ref, exact_file_reply
from app.services.tools.file_scope import FileScope, ToolRestriction
from app.services.tools.schemas import ExternalSource


class FileReplyTests(unittest.TestCase):
    def test_only_an_unambiguous_authorized_exact_id_is_projected(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        ProjectFile.__table__.create(engine)
        db = self.enterContext(Session(engine))

        def add(key, name, owner="user", project="project"):
            db.add(ProjectFile(id=key, file_name=name, kind="file", storage_key="private",
                               user_id=owner, project_id=project))
            db.flush()

        add("x", "example.md")
        identity = "3c9e6679-f5f4-47ce-8c9a-ea3b04368558"
        add(identity, "another.md")
        add("other", "other.md", owner="different")
        add("outside", "outside.md", project="another")
        add("sensitive", "private.pem")
        scans = []
        event.listen(engine, "before_cursor_execute", lambda conn, cur, sql, *args: scans.append(sql))
        catalog = ToolCatalog()
        tool = catalog.get(READ)
        resolver = SimpleNamespace(is_tool_enabled_for_workspace=lambda **kw: True)
        executor = SimpleNamespace(user_id="user", project_id="project", catalog=catalog,
                                   credential_resolver=resolver)
        context = SimpleNamespace(service=SimpleNamespace(db=db, executor=executor))

        def check(reply, *, previous="请读取工作区文件。", current=None, definition=tool, field=FILE_FIELD):
            context.recent_messages = [dict(role="user", content=previous), dict(role="assistant", content="标识？")]
            context.file_scope, context.query = current, reply
            executor.action_guard = ToolActionGuard(ActionScope(reply, file_scope=current))
            return exact_file_reply(context, definition, field)

        self.assertEqual(check(identity), identity)
        self.assertEqual(check(identity + "。"), identity)
        missing = replace(tool, input_schema={"properties": {"file_id": {"type": "string"}}})
        self.assertIsNone(check("x", definition=missing))
        self.assertEqual(check("x"), "x")
        self.assertEqual(check("x。"), "x")
        for reply in ("x。。", "改成 x", "unknown", "example.md", "sensitive", "outside", "other"):
            self.assertIsNone(check(reply))
        self.assertIsNone(check("x", previous="请读取工作区文件 file_id=y。"))
        self.assertIsNone(check("x", previous="不要使用工具。"))
        self.assertIsNone(check("x", current=FileScope(ToolRestriction(deny=frozenset({"x"})), frozenset())))
        self.assertIsNone(check("x", definition=replace(tool, enabled_by_default=False)))
        self.assertIsNone(check("x", field=dict(FILE_FIELD, argument="start_line")))
        self.assertTrue(scans)
        self.assertFalse(any("parsed_text" in sql or "storage_key" in sql for sql in scans))
        add("x。", "second.md")
        self.assertIsNone(check("x。"))
        resolver.is_tool_enabled_for_workspace = lambda **kw: False
        self.assertIsNone(check("x"))

    def test_completed_reply_requires_same_full_current_page_and_excerpt(self):
        meta = dict(file_id="x", revision_id="r", line_start=1, start_char=0, tool_key=READ,
                    coverage_complete=True, page_body_chars=3, raw={"content": "abc"})

        def ref(excerpt="abc", **changes):
            source = ExternalSource("workspace_file_read", "workspace", "test", "abc", metadata={**meta, **changes})
            return complete_reply_ref("x", [source], dict(observations=[dict(ref=1, excerpt=excerpt)]))

        self.assertEqual(ref(), 1)
        for changed in (dict(file_id="y"), dict(line_start=2), dict(start_char=1), dict(next_line=2, next_char=0),
                        dict(quality_status="invalid"), dict(agent_evidence_stale=True), dict(coverage_complete=False),
                        dict(excerpt="a"), dict(excerpt=None), dict(citation_body_truncated=True)):
            self.assertIsNone(ref(**changed))
