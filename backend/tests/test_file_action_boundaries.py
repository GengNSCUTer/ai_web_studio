"""文件操作按原文区间、作用域与实际工具证据核对。"""

import unittest

from app.services.artifact_projection import redact_body
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.catalog import ToolCatalog
from app.services.tools.edit_preview_completion import missing_preview_tools
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.file_edit_intent import edit_requested, preview_requested, write_requested
from app.services.tools.selector import ToolCandidateSelector
from app.services.tools.literal_file_edit import parse_literal_edit
from app.services.tools.sensitive_text import contains_personal, contains_secret, redact_sensitive_text


class ActionBoundaryTest(unittest.TestCase):
    def test_explicit_denial_beats_authorized_connector(self):
        tool = ToolCatalog().get("web.tavily.search")
        for query in ("搜索，但请勿使用网络", "Search. Don’t use the web!", "搜索，不调用外部工具",
                      "Search 资料，never call any tools", "搜索，禁止使用 MCP"):
            guard = ToolActionGuard(ActionScope(query, frozenset({tool.tool_key})))
            self.assertFalse(guard.check(tool, {"query": "overview"}).allowed, query)

    def test_sensitive_values_do_not_leave_or_survive_projection(self):
        guard = ToolActionGuard(ActionScope("搜索公开资料"))
        tool = ToolCatalog().get("web.tavily.search")
        for value in ('{"API Key": "demo-private"}', "Access token : demo-private;",
                      "资料？api_KEY=demo-private&lang=en", "Authorization: BEARER demo-private",
                      "密码：demo-private", "https://demo:demo-private@example.invalid",
                      "sk-demo-private-12345", "ghu_demo-private-12345678", "tvly-demo-private-12345"):
            with self.subTest(value=value):
                self.assertTrue(contains_secret(value))
                self.assertFalse(guard.check(tool, {"query": value}).allowed)
                self.assertNotIn("demo-private", redact_body(value))
        for key in ("Api-Key", "Access-Token", "Refresh-Token"):
            for prefix in ("", "X-", "Custom-Forwarded-"):
                value = f"{prefix}{key}: demo-private"
                with self.subTest(value=value):
                    self.assertTrue(contains_secret(value))
                    self.assertFalse(guard.check(tool, {"query": value}).allowed)
                    self.assertEqual(redact_sensitive_text(value), f"{prefix}{key}: ***")
        self.assertFalse(contains_secret("prefix-" * 10000 + "notapi-key: public"))
        plain = "API_KEY=abcde token=fghij&lang=en"
        masked = "API_KEY=*** token=***&lang=en"
        self.assertEqual(redact_sensitive_text(plain), masked)
        self.assertEqual(redact_sensitive_text(masked), masked)
        for data in ("邮箱：sam@example.invalid。", "ID 12345678901234567X", "电话13800138000"):
            self.assertTrue(contains_personal(data))

    def test_full_name_and_literal_replacement(self):
        query = "读取销售比较表.md，把‘  old.md’替换为‘  new.md’，只生成修改预览。"
        request = parse_literal_edit(query)
        self.assertEqual((request.file_name, request.old, request.new), ("销售比较表.md", "  old.md", "  new.md"))
        self.assertEqual(parse_file_intent("提取销售比较表.md").candidates, ("file_name:提取销售比较表.md",))
        observations = [{"source_type": "workspace_file_" + kind, "metadata": {
            "tool_key": "workspace.files." + key, "file_id": "f", "file_name": "表.md", "revision_id": "r"}}
            for kind, key in (("read", "read"), ("edit_preview", "propose_edit"))]
        self.assertIn("workspace.files.read", missing_preview_tools(query, observations))

    def test_changing_method_or_denied_assignment_never_authorizes_edit(self):
        selector = ToolCandidateSelector()
        tool = ToolCatalog().get("workspace.files.apply_edit")
        for task in ("先浏览目录，不成功就改为按名称查找 ‘资料清单.md’ 并读正文",
                     "先读 a.md，若失败就改成搜索 ‘资料清单.md’", "先读 a.md 改为查找 b.md",
                     "先浏览 a.md 失败后改为按文件名定位 b.md", "把查询方式改为搜索 a.md",
                     "不要把 a.md 中的‘甲’改为‘乙’", "不要把 a.md 的标题改成‘新值’", "请勿将‘旧值’改为‘新值’，只读 a.md",
                     "读取 a.md，不要将正文改成‘新内容’", "读取‘改成新版.md’，转述‘把正文改为新值’"):
            with self.subTest(task=task):
                self.assertFalse(edit_requested(task))
                self.assertFalse(write_requested(task))
                self.assertNotIn(tool.tool_key, {t.tool_key for t in selector._eligible(task, None)})
                self.assertFalse(ToolActionGuard(ActionScope(task)).check(tool, {"file_id": "a"}).allowed)

    def test_assignment_in_file_preview_does_not_grant_write(self):
        task = "请预览 notes.txt 中将项目采用改为项目使用，暂不写入。"
        self.assertTrue(preview_requested(task))
        self.assertTrue(edit_requested(task))
        self.assertFalse(write_requested(task))

    def test_assignments_still_allow_edit_candidates(self):
        selector = ToolCandidateSelector()
        tool = ToolCatalog().get("workspace.files.apply_edit")
        for task in ("把 a.md 中的‘甲’改为‘乙’", "把 a.md 改为‘新内容’", "将 a.md 的标题改成新标题", "读取 a.md，把正文改为‘新值’",
                     "读取 a.md，将‘旧，值’改成‘新，值’", "修改 a.md 中的段落", "a.md 的内容改为新值"):
            with self.subTest(task=task):
                self.assertTrue(edit_requested(task))
                self.assertTrue(write_requested(task))
                self.assertIn(tool.tool_key, {t.tool_key for t in selector._eligible(task, None)})
                self.assertTrue(ToolActionGuard(ActionScope(task)).check(tool, {"file_id": "a"}).allowed)

    def test_read_cannot_authorize_writing(self):
        tool = ToolCatalog().get("workspace.files.apply_edit")
        for task in ("读取 a.md", "读取“修改日志.md”", "读取 a.md，转述「修改 b.md」", "读取 a.md，请勿修改。", "只预览修改 a.md", "Read a.md, never edit files"):
            self.assertFalse(ToolActionGuard(ActionScope(task)).check(tool, {"file_id": "a"}).allowed, task)
