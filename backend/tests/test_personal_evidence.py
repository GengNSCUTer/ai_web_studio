"""隔离验证个人任务来源覆盖、历史比较及正式交付条件。"""

from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.api.routes.personal import receipt
from app.models.personal import PersonalTask, PersonalRun
from app.models.project_file import ProjectFile
from app.services.personal_bridge import compare_source, invoke, sources_ready
from app.services.personal_tasks import now
from app.services.personal_worker import complete, prompt_for
from app.services.tools.public_research import map_public_research_text
from backend.tests import test_personal_tools as fixtures


URL = "https://example.org/page"


class Evidence(unittest.TestCase):
    tearDown = fixtures.PersonalTools.tearDown
    call = fixtures.PersonalTools.call

    def setUp(self):
        fixtures.PersonalTools.setUp(self)
        self.run.created_at = now()
        self.task.urls = [URL]

    def fetch(self, body, metadata=None):
        if metadata is None:
            source, = map_public_research_text(payload="URL: " + URL + "\n" + body,
                provider="exa", profile="fetched_pages", arguments={"urls": [URL]})
        else:
            source = SimpleNamespace(url=URL, display_text=body, metadata=metadata)
        response = SimpleNamespace(status="success", sources=[source])
        with patch("app.services.personal_tools.ToolExecutor.execute", AsyncMock(return_value=(response, {}))):
            result = self.call("web", "fetch", url=URL)
        self.assertEqual(result["status"], "ok")
        compare_source(self.db, self.task, self.run, "studio_web", "fetch", {"url": URL}, result)
        return dict(group="studio_web", action="fetch", arguments={"url": URL}, result=result)

    def previous(self, call, minutes=1):
        self.db.add(PersonalRun(task_id="t", user_id="u", status="succeeded", calls={"c": call},
                                created_at=self.run.created_at - timedelta(minutes=minutes)))
        self.db.flush()

    def test_excerpt_hides_tail_change(self):
        head = "相同开头" * 2400
        self.previous(self.fetch(head + "旧尾部"))
        data = receipt(self.fetch(head + "新尾部"))["data"]
        self.assertNotIn("unchanged", data)
        self.assertTrue(data["truncated"])
        self.assertEqual(data["coverage"], "excerpt")
        self.assertFalse(data["visible_changed"])
        self.assertNotIn("相同开头", str(data))
        self.assertEqual(receipt(self.fetch(head[:80]))["data"]["coverage"], "excerpt")

    def test_unknown_does_not_replace_complete_baseline(self):
        head = "相同开头" * 2400
        self.previous(self.fetch(head + "旧尾部", {"full_text": True}), 2)
        unknown = self.fetch(head + "新尾部", {})
        self.assertNotIn("unchanged", receipt(unknown))
        self.assertEqual(receipt(unknown)["data"]["coverage"], "unknown")
        self.assertTrue(receipt(unknown)["data"]["visible_changed"])
        self.previous(unknown)
        self.assertNotIn("unchanged", receipt(self.fetch(head + "新尾部", {})))
        full = receipt(self.fetch(head + "新尾部", {"full_text": True}))
        self.assertFalse(full["unchanged"])
        self.assertFalse(full["data"]["visible_changed"])
        self.assertTrue(receipt(self.fetch(head + "旧尾部", {"full_text": True}))["unchanged"])
        local = receipt(self.fetch(head * 3, {"full_text": True, "truncated": False}))
        self.assertNotIn("unchanged", local)
        self.assertTrue(local["data"]["truncated"])

    def test_complete_sources_must_still_match(self):
        self.db.add(ProjectFile(id="s", project_id="p", user_id="u", kind="text", file_name="in.md",
                                storage_key="u/in", parsed_text="资料"))
        (self.root / "u/in").write_text("资料")
        self.db.flush()
        self.task.file_ids = ["s"]
        for fid in ("s", "f"):
            read = self.call("project", "read_file", file_id=fid)
            self.run.calls[fid] = dict(group="studio_project", action="read_file", arguments={"file_id": fid}, result=read)
        args = {"expected_revision_id": read["data"]["revision_id"]}
        for meta in ({}, {"truncated": True, "full_text": True}, {"truncated": False}):
            self.run.calls["web"] = self.fetch("资料", meta)
            self.assertFalse(sources_ready(self.task, self.run, args, db=self.db))
        self.run.calls["web"] = self.fetch("资料", {"full_text": True})
        self.assertTrue(sources_ready(self.task, self.run, args, db=self.db))
        (self.root / "u/in").write_text("新原件")
        self.assertFalse(sources_ready(self.task, self.run, args, db=self.db))
        (self.root / "u/in").write_text("资料")
        self.db.get(ProjectFile, "s").parsed_text = "新资料"
        self.db.flush()
        self.assertFalse(sources_ready(self.task, self.run, args, db=self.db))

    def finish(self, report_id, calls):
        stamp = now()
        task = PersonalTask(id="t", user_id="u", title="任务", key="key", project_id="p", goal="报告",
            file_ids=[], urls=[URL], report_file_id=report_id, schedule="manual", timezone="Asia/Shanghai",
            notify_feishu=False, created_at=stamp, updated_at=stamp)
        self.db.add(task)
        run = PersonalRun(id="r", task_id="t", user_id="u", status="running", created_at=stamp, lease="l",
            lease_until=stamp + timedelta(minutes=1), calls=calls)
        self.db.add(run)
        self.db.flush()
        self.assertIn("coverage=complete", prompt_for(self.db, task, run))
        complete(self.db, "u", ("t", "r", "l", {}), "调研摘要")
        return run

    def test_partial_report_keeps_research_summary(self):
        run = self.finish("f", {"web": self.fetch("资料", {})})
        self.assertEqual(run.status, "failed")
        self.assertIn("部分交付", run.error)
        self.assertEqual(run.summary, "调研摘要")

    def test_research_accepts_excerpt_with_warning(self):
        run = self.finish(None, {"web": self.fetch("正文" * 4200)})
        self.assertEqual(run.status, "succeeded")
        self.assertIn("节选", run.summary)
        self.assertIn("调研摘要", run.summary)

    def test_research_missing_read_notifies_owner(self):
        run = self.finish(None, {})
        self.assertIn("未读到", run.summary)

    def test_legacy_receipt_hides_unsupported_claim_and_private_data(self):
        legacy = self.fetch("调研正文", {})
        legacy["result"]["data"] = dict(url=URL + "?private=value#anchor", unchanged=True, content="调研正文")
        public = receipt(legacy)
        self.assertEqual(public["data"], dict(url=URL, coverage="unknown", truncated=None))
        self.assertNotIn("unchanged", public)

    def test_no_full_text_claim_beyond_ten_recent_runs(self):
        self.previous(self.fetch("旧全文", {"full_text": True}), 11)
        excerpt = self.fetch("节选", {"truncated": True})
        for i in range(1, 11):
            self.previous(excerpt, i)
        self.assertNotIn("unchanged", receipt(self.fetch("新全文", {"full_text": True})))

    def test_complete_report_reuses_revision_after_reread(self):
        read = self.call("project", "read_file", file_id="f")
        self.run.calls["read"] = dict(group="studio_project", action="read_file", arguments={"file_id": "f"}, result=read)
        self.assertEqual(receipt(self.run.calls["read"])["data"]["coverage"], "complete")
        args = dict(expected_revision_id=read["data"]["revision_id"], content=read["data"]["content"])
        record = dict(group="studio_document", action="update_report", arguments=args)
        self.run.calls["excerpt"] = self.fetch("节选", {"truncated": True})
        self.assertEqual(invoke(self.db, self.task, self.run, "write", record)["status"], "denied")
        self.run.calls["reread"] = self.fetch("节选及完整尾部", {"full_text": True})
        write = invoke(self.db, self.task, self.run, "write", record)
        self.assertEqual(write["status"], "ok")
        self.assertTrue(write["data"]["unchanged"])
        self.assertEqual(write["data"]["revision_id"], args["expected_revision_id"])
        self.run.calls["write"] = dict(**record, result=write)
        self.assertEqual(self.finish("f", self.run.calls).status, "succeeded")
