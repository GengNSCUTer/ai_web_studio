"""文件名必须按原文完整绑定，禁读同名文件不能靠改用 ID 绕过。"""

import unittest

from sqlalchemy import select

from app.models.agent_runtime import FileRevision
from app.models.project_file import ProjectFile
from app.services.tools.executor import ToolExecutor
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.file_scope import resolve_file_scope
from app.services.tools.task_spec import build_task_spec
from backend.tests import test_auto_agent as auto
from backend.tests.test_workspace_file_tools import build_call


class UnicodeReferenceTest(unittest.TestCase):
    def test_spans_roles_and_completion(self):
        for query, allowed, denied in (
            ("读取 公告.md，不要读取 草案.md", "公告.md", "草案.md"),
            ("不要读取草案.md，读取公告.md", "公告.md", "草案.md"),
            ("读取工作区文件notes.txt，不要读取工作区文件草案.md", "notes.txt", "草案.md"),
            ("读取销售plan.md，跳过plan.md", "销售plan.md", "plan.md"),
            ("跳过销售plan.md，读取plan.md", "plan.md", "销售plan.md"),
            ("读取公告.md不要读取草案.md", "公告.md", "草案.md"),
            ("读取比较表.md，跳过阅读笔记.md", "比较表.md", "阅读笔记.md"),
            ("读取 阅读笔记.md，跳过 比较表.md", "阅读笔记.md", "比较表.md"),
            ("读取 résumé.md，跳过 rés.md", "résumé.md", "rés.md"),
            ("Do not read b.md, read a.md", "a.md", "b.md"),
        ):
            with self.subTest(query=query):
                intent = parse_file_intent(query)
                self.assertFalse(intent.forbid_files)
                self.assertEqual(intent.required, ("file_name:" + allowed,))
                self.assertEqual(intent.targets("excluded"), ("file_name:" + denied,))
                self.assertEqual({query[r.start:r.end] for r in intent.references}, {allowed, denied})
                self.assertEqual(build_task_spec(query=query, auto=True).required_files, intent.required)

    def test_trailing_denial_applies_only_to_the_last_object(self):
        for query in ("读取 主表.md，副表.md 是旧版本，不得读取。", "读取 主表.md 和《副表.md》不要读取",
                      "读取 主表.md，不要读取 副表.md", "读取 主表.md，副表.md 别读。"):
            with self.subTest(query=query):
                intent = parse_file_intent(query)
                self.assertEqual(intent.required, ("file_name:主表.md",))
                self.assertEqual(intent.targets("excluded"), ("file_name:副表.md",))
                self.assertFalse(intent.candidates)
        for tail in ("，不要联网", "，不要读取网页", "。不得读取。", "\n不得读取。", "，保存结果，不要读取。"):
            with self.subTest(tail=tail):
                self.assertEqual(parse_file_intent("读取 主表.md" + tail).required, ("file_name:主表.md",))

    def test_quoted_commands_do_not_grant_access(self):
        for query in ("转述「读取《季度 plan.md》」", "「读取 plan.md」", "阅读『示例：读取「plan.md」』"):
            with self.subTest(query=query):
                intent = parse_file_intent(query)
                self.assertFalse(intent.required)
                self.assertFalse(intent.candidates)
                self.assertTrue(intent.targets("other"))

    def test_literals_and_global_bans(self):
        for query in ("读取“阅读笔记.md”和“比较表.md”", "读取 阅读笔记.md 和 比较表.md"):
            self.assertEqual(parse_file_intent(query).required, ("file_name:阅读笔记.md", "file_name:比较表.md"))
        for query in ("不要读取草..案.md", "不要读取任何文件公告.md", "只使用网页，读取公告.md", "不要读取文件，读取销售plan.md"):
            self.assertTrue(parse_file_intent(query).forbid_files)
            self.assertIsNone(build_task_spec(query=query, auto=True))


class UnicodeWorkspaceTest(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    fixture = auto.AutoAgentTest.fixture
    run_agent = auto.AutoAgentTest.run_agent

    def prepare(self):
        _, _, store = self.fixture()
        with self.sessions() as db:
            for key, name in (("s", "销售plan.md"), ("p", "plan.md"), ("b", "草案.md"), ("c", "草案.md")):
                db.add(ProjectFile(id=key, file_name=name, project_id="p", user_id="u", kind="text",
                                   storage_key=key, parsed_text="合成正文" + key))
            db.commit()
        return store

    def test_paired_quotes_bind_full_name_and_preserve_exclusions(self):
        self.prepare()
        with self.sessions() as db:
            db.add(ProjectFile(id="q", file_name="季度 plan.md", project_id="p", user_id="u",
                               kind="text", storage_key="q", parsed_text="季度报告"))
            db.commit()
            for left, right in ("《》", "〈〉", "「」", "『』"):
                name = f"{left}季度 plan.md{right}"
                for query, expected in ((f"读取{name}", {"q"}), (f"不要读取{name}，读取plan.md", {"p"})):
                    with self.subTest(query=query):
                        intent = parse_file_intent(query)
                        self.assertFalse(intent.forbid_files)
                        ref = intent.references[0]
                        self.assertEqual(query[ref.start:ref.end], name)
                        self.assertEqual(ref.target, "file_name:季度 plan.md")
                        self.assertEqual(ref.role, "excluded" if query.startswith("不要") else "required")
                        scope = resolve_file_scope(intent, db=db, user_id="u", project_id="p",
                                                   constrain_targets=True)
                        self.assertEqual(set(db.scalars(scope.restrict(select(ProjectFile.id)))), expected)

    def test_sql_scope_filters_every_duplicate_and_conflict(self):
        self.prepare()
        with self.sessions() as db:
            for constrained in (False, True):
                for query, expected in (("跳过草案.md", {"f", "s", "p"}),
                                        ("不要读取工作区文件草案.md", {"f", "s", "p"}),
                                        ("读取销售plan.md，跳过plan.md", {"s"} if constrained else {"f", "s", "b", "c"}),
                                        ("读取销售plan.md，跳过销售plan.md", set())):
                    scope = resolve_file_scope(parse_file_intent(query), db=db, user_id="u", project_id="p",
                                               constrain_targets=constrained)
                    self.assertEqual(set(db.scalars(scope.restrict(select(ProjectFile.id)))), expected)

    async def test_direct_calls_omit_all_excluded_ids(self):
        self.prepare()
        with self.sessions() as db:
            executor = ToolExecutor(db=db, user_id="u", project_id="p", original_task="跳过草案.md，跳过销售plan.md")
            listing, _ = await executor.execute(build_call("workspace.files.list", {}))
            self.assertEqual({row["file_id"] for row in listing.sources[0].metadata["raw"]["files"]}, {"f", "p"})
            for key in ("s", "b", "c"):
                result, _ = await executor.execute(build_call("workspace.files.read", {"file_id": key}))
                self.assertEqual(result.status, "skipped")
                self.assertFalse(result.sources)

    async def test_agent_list_search_and_read_use_only_the_complete_name(self):
        store = self.prepare()
        model = auto.ScriptedModel(auto.plan_call("workspace.files.list"),
                                   auto.plan_call("workspace.files.search", {"query": "合成正文"}, "search"),
                                   auto.plan_call("workspace.files.read", {"file_id": "s"}, "read"),
                                   {"action": "finish"})
        result = await self.run_agent(store, model, "读取销售plan.md，跳过plan.md，不要读取草案.md")
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assertIn("合成正文s", result.context_text)
        self.assertEqual(store.attempts_used(), 3)
        with self.sessions() as db:
            self.assertEqual(set(db.scalars(select(FileRevision.project_file_id))), {"s"})

    async def test_unmatched_candidate_cannot_authorize_a_suffix(self):
        store = self.prepare()
        model = auto.ScriptedModel(auto.plan_call("workspace.files.read", {"file_id": "f"}), {"action": "finish"})
        result = await self.run_agent(store, model, "请帮我提炼notes.txt的核心")
        self.assertFalse(result.sources)
        self.assertEqual(store.attempts_used(), 0)
