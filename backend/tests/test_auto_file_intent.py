"""原始任务限制、同轮模型声明与文件执行共用的一组离线回归。"""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sqlalchemy import select

from app.models.agent_runtime import FileRevision
from app.models.project_file import ProjectFile
from app.services.agent_graph import tool_rounds
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.chat_context_assembly_service import ChatContextAssemblyService
from app.services.context_governance_service import ContextGovernanceService
from app.services.tools.agent_requirements import check_requirements, merge_requirements
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.catalog import ToolCatalog
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.file_scope import ToolRestriction
from app.services.tools.plan_input import RequirementInput
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.tools.task_spec import build_task_spec, missing_file_targets
from backend.tests import test_auto_agent as auto
from backend.tests import test_final_completion as final
from backend.tests.test_file_target_completion import read


READ = "workspace.files.read"
FINISH = {"action": "finish"}


def resource(target, anchor=None):
    return RequirementInput(kind="resource", target=target, anchor=anchor or target).model_dump()


class IntentTests(unittest.TestCase):
    def test_restricted_references_have_original_positions_and_roles(self):
        for query in ("读取 a.md，不要读取工作区文件 file_id=b", "不要读取工作区文件 file_id=b，读取 a.md",
                      "Read a.md, do not read workspace file file_id=b",
                      "Don't read workspace file file_id=b, only read a.md"):
            with self.subTest(query=query):
                intent = parse_file_intent(query)
                self.assertFalse(intent.forbid_files)
                self.assertEqual(intent.required, ("file_name:a.md",))
                self.assertEqual(intent.targets("excluded"), ("file_id:b",))
                self.assertEqual({query[r.start:r.end] for r in intent.references}, {"a.md", "file_id=b"})
                self.assertEqual(merge_requirements([], [resource("b", "file_id=b"), resource("c", "a.md")], query), [])

    def test_quoted_names_are_atomic_and_output_or_quote_cannot_become_a_goal(self):
        query = '比较 a.md 和 “Read Me.md”，输出 result.md。引文“读取 secret.md”。'
        spec = build_task_spec(query=query, auto=True)
        self.assertEqual(spec.required_files, ("file_name:a.md", "file_name:Read Me.md"))
        self.assertEqual(missing_file_targets(spec, [read("a.md")]), ("file_name:Read Me.md",))
        self.assertEqual(merge_requirements([], [resource("result.md"), resource("secret.md")], query), [])
        for text in ('“读取 a.md”是什么意思？', 'Explain the example "read a.md".', "工作区文件名的含义是什么？"):
            self.assertIsNone(build_task_spec(query=text, auto=True))

    def test_declared_name_cannot_be_verified_by_an_artifact_or_other_id(self):
        requirements = merge_requirements([], [resource("notes.txt")], "提炼 notes.txt 的要点")
        self.assertEqual(len(requirements), 1)
        source = read("notes.txt")
        source.source_type = "agent_artifact_read"
        self.assertEqual(check_requirements(requirements, [source])[0]["status"], "unverified")
        self.assertEqual(check_requirements(requirements, [read("other.txt", "notes.txt")])[0]["status"], "unverified")

    def test_independent_guard_checks_excluded_id_and_file_name(self):
        guard = ToolActionGuard(ActionScope("读取 a.md，不要读取工作区文件 file_id=b 和 private.txt"))
        catalog = ToolCatalog()
        self.assertTrue(guard.check(catalog.get(READ), {"file_id": "a"}).allowed)
        self.assertFalse(guard.check(catalog.get(READ), {"file_id": "b"}).allowed)
        self.assertFalse(guard.check(catalog.get("workspace.files.search"), {"file_name": "private.txt"}).allowed)
        self.assertFalse(guard.check(catalog.get("sandbox.execute"), {"file_ids": ["b"]}).allowed)

    def test_explicit_global_ban_and_empty_allow_are_not_unrestricted(self):
        for query in ("不要读取工作区文件，只读取 a.md", "Do not read workspace files, only read a.md",
                      "不要读取任何文件 a.md", "只使用网页，读取 a.md"):
            self.assertTrue(parse_file_intent(query).forbid_files)
            self.assertIsNone(build_task_spec(query=query, auto=True))
        self.assertFalse(ToolRestriction(allow=frozenset()).admits(READ))
        self.assertFalse(ToolRestriction(frozenset({READ}), frozenset({READ})).admits(READ))
        self.assertTrue(ToolRestriction(deny=frozenset({"other"})).admits(READ))


class AutoFileScopeTest(unittest.IsolatedAsyncioTestCase):
    setUp = auto.AutoAgentTest.setUp
    tearDown = auto.AutoAgentTest.tearDown
    create = auto.AutoAgentTest.create
    call = auto.AutoAgentTest.call
    fixture = auto.AutoAgentTest.fixture
    run_agent = auto.AutoAgentTest.run_agent
    expire_and_claim = auto.AutoAgentTest.expire_and_claim

    def add_second(self, name="private.txt"):
        with self.sessions() as db:
            db.add(ProjectFile(id="b", user_id="u", project_id="p", kind="text", mime_type="text/plain",
                file_name=name, storage_key="tests/b", parsed_text="被排除的正文"))
            db.commit()

    def assert_no_private_read(self):
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(FileRevision).where(FileRevision.project_file_id == "b")))

    async def test_mixed_query_exposes_permitted_read_only_and_rejects_false_goal(self):
        _, _, store = self.fixture()
        self.add_second()
        query = "读取 notes.txt，不要读取工作区文件 file_id=b"
        first = auto.plan_call(READ, {"file_id": "f"})
        first["requirements"] = [resource("b", "file_id=b"), resource("private.txt", "notes.txt")]
        model = auto.ScriptedModel(first, FINISH)
        result = await self.run_agent(store, model, query)
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assertEqual(result.details["agent_declared_requirements"], [])
        self.assertIn("短事务", result.context_text)
        self.assert_no_private_read()

    async def test_single_exclusion_keeps_search_available_but_omits_private_content(self):
        _, _, store = self.fixture()
        self.add_second()
        query = "在其他工作区文件里找短事务，不要读取工作区文件 private.txt"
        search = auto.plan_call("workspace.files.search", {"query": "短事务"})
        result = await self.run_agent(store, auto.ScriptedModel(search, FINISH), query)
        self.assertTrue(result.sources)
        self.assertEqual([s.metadata["file_id"] for s in result.sources], ["f"])
        self.assert_no_private_read()

    async def test_english_non_keyword_goal_checks_retained_evidence(self):
        _, _, store = self.fixture()
        self.add_second()
        query = "What tradeoffs does notes.txt highlight?"
        self.assertIsNone(build_task_spec(query=query, auto=True))
        first = auto.plan_call(READ, {"file_id": "f"})
        first["requirements"] = [resource("notes.txt")]
        model = auto.ScriptedModel(first, FINISH)
        result = await self.run_agent(store, model, query)
        self.assertEqual(model.requests[0]["file_candidates"], ["notes.txt"])
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assertEqual(len(model.requests), 2)
        service = ContextGovernanceService()
        assembly = SimpleNamespace(query=query, tool_run_mode="auto", skill_context=None, external_context_result=result,
            runtime=SimpleNamespace(governance_service=service), conversation=SimpleNamespace(id="c"),
            assistant_id="a", assistant_generation_id="g")
        owner = SimpleNamespace(tool_trace_repo=Mock(), user_id="u")
        for sources, status in ((result.sources, "complete"), ([], "blocked")):
            assembly.governed_context = service.govern_messages(final.prompt(sources).messages)
            ChatContextAssemblyService._recheck_final_completion(owner, assembly, None,
                result.details["agent_declared_requirements"])
            completion = result.details["tool_task_completion"]
            self.assertEqual(completion["status"], status)
            self.assertEqual(completion["reason"], "completed" if sources else "task_evidence_incomplete")

    async def test_chinese_non_keyword_goal_survives_worker_recovery(self):
        rid, _, store = self.fixture()
        self.add_second()
        query = "提炼 notes.txt 的核心取舍。"
        first = auto.plan_call(READ, {"file_id": "f"})
        first["requirements"] = [resource("notes.txt")]
        request = tool_rounds.request_plan

        async def stop_before_second(state, context):
            if state["round_index"] == 2:
                raise asyncio.CancelledError
            return await request(state, context)

        with self.assertRaises(asyncio.CancelledError), patch.object(tool_rounds, "request_plan", stop_before_second):
            await self.run_agent(store, auto.ScriptedModel(first), query)
        resumed = self.expire_and_claim(rid)
        model = auto.ScriptedModel(FINISH)
        result = await self.run_agent(resumed, model, query)
        self.assertEqual(model.requests[0]["requirements"][0]["status"], "verified")
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assertIn("无需计算", model.requests[0]["file_goal_hint"])
        self.assertIn("要求均已满足时 finish", model.requests[0]["file_goal_hint"])
        self.assertEqual(resumed.attempts_used(), 1)

    async def test_discovery_without_declaration_preserves_next_round_file_tools(self):
        _, _, store = self.fixture()
        selected = auto.plan_call(READ, {"file_id": "f"})
        selected["requirements"] = [resource("notes.txt")]
        model = auto.ScriptedModel({"action": "discover", "focus": READ}, selected, FINISH)
        result = await self.run_agent(store, model, "提炼 notes.txt 的取舍")
        self.assertIn(READ, {tool["tool_key"] for tool in model.requests[1]["tools"]})
        self.assertEqual(store.attempts_used(), 1)
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_only_finish_after_all_declared_files_have_evidence(self):
        _, _, store = self.fixture()
        self.add_second("next.txt")
        first = auto.plan_call(READ, {"file_id": "f"})
        first["requirements"] = [resource("notes.txt"), resource("next.txt")]
        model = auto.ScriptedModel(first, auto.plan_call(READ, {"file_id": "b"}, "second"), FINISH)
        result = await self.run_agent(store, model, "提炼 notes.txt 与 next.txt 的取舍。")
        self.assertEqual([row["status"] for row in model.requests[1]["requirements"]], ["verified", "unverified"])
        self.assertNotIn("finish", model.requests[1]["file_goal_hint"])
        self.assertIn("finish", model.requests[2]["file_goal_hint"])
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_additional_declaration_uses_original_candidates_across_rounds(self):
        _, _, store = self.fixture()
        self.add_second("next.txt")
        first = auto.plan_call(READ, {"file_id": "f"})
        second = auto.plan_call(READ, {"file_id": "b"}, "second")
        first["requirements"] = [resource("notes.txt")]
        second["requirements"] = [resource("next.txt")]
        result = await self.run_agent(store, auto.ScriptedModel(first, second, FINISH),
                                      "提炼 notes.txt 与 next.txt 的取舍。")
        self.assertEqual([s.metadata["file_id"] for s in result.sources], ["f", "b"])
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_explicit_read_and_model_selected_candidate_share_the_same_round(self):
        _, _, store = self.fixture()
        self.add_second("next.txt")
        plan = auto.plan_call(READ, {"file_id": "f"})
        plan["calls"].extend(auto.plan_call(READ, {"file_id": "b"}, "second")["calls"])
        plan["requirements"] = [resource("next.txt")]
        result = await self.run_agent(store, auto.ScriptedModel(plan, FINISH),
                                      "读取 notes.txt，提炼 next.txt 的取舍。")
        self.assertEqual({s.metadata["file_id"] for s in result.sources}, {"f", "b"})
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_discussion_of_same_name_does_not_force_a_read(self):
        _, _, store = self.fixture()
        model = auto.ScriptedModel(FINISH)
        result = await self.run_agent(store, model, "notes.txt 这种文件名的含义是什么？")
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(store.attempts_used(), 0)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "no_tool_needed")

    async def test_exact_lookup_argument_carries_scope_without_duplicate_declaration(self):
        _, _, store = self.fixture()
        self.add_second()
        model = auto.ScriptedModel(auto.plan_call("workspace.files.list", {"file_name": "notes.txt"}),
                                   auto.plan_call(READ, {"file_id": "f"}, "read"), FINISH)
        result = await self.run_agent(store, model, "Key tradeoffs in notes.txt?")
        self.assertEqual((len(model.requests), store.attempts_used()), (3, 2))
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        self.assert_no_private_read()

    async def test_declared_filename_mistaken_for_id_is_repaired_before_dispatch(self):
        _, _, store = self.fixture()
        name = "winter notes.txt"
        self.add_second(name)
        wrong = {**auto.plan_call(READ, {"file_id": name}), "requirements": [resource(name)]}

        def repair(request):
            self.assertEqual(store.attempts_used(), 0)
            self.assertIn("file_id 中误填了文件名", request["correction"])
            return auto.plan_call("workspace.files.list", {"file_name": name})

        model = auto.ScriptedModel(wrong, repair, auto.plan_call(READ, {"file_id": "b"}, "read"), FINISH)
        result = await self.run_agent(store, model, "What are the tradeoffs in “winter notes.txt”?")
        self.assertEqual((len(model.calls), store.attempts_used()), (4, 2))
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_arbitrary_file_id_cannot_use_filename_repair(self):
        _, _, store = self.fixture()
        self.add_second()
        wrong = {**auto.plan_call(READ, {"file_id": "b"}), "requirements": [resource("notes.txt")]}
        model = auto.ScriptedModel(wrong, FINISH)
        result = await self.run_agent(store, model, "Key tradeoffs in notes.txt?")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "action_scope_denied")
        self.assertEqual((len(model.calls), store.attempts_used()), (1, 0))
        self.assert_no_private_read()

    async def test_exact_scope_without_keyword_hit_can_locate_then_read_and_compute(self):
        _, _, store = self.fixture()
        with self.sessions() as db:
            db.get(ProjectFile, "f").parsed_text = "本期已收 125，未收 25。"
            db.commit()
        first = auto.plan_call("workspace.files.search", {"query": "nonexistingword", "file_name": "notes.txt"})

        def read_candidate(request):
            row = request["execution"]["observations"][0]
            self.assertEqual(row["metadata"]["locator_name"], "notes.txt")
            self.assertNotIn("file_id", row["metadata"])
            self.assertNotIn("本期已收", str(row))
            return auto.plan_call(READ, {"file_id": row["metadata"]["locator_id"]}, "read")

        def calculate(request):
            self.assertIn("calculation.compute", {item["tool_key"] for item in request["tools"]})
            return auto.plan_call("calculation.compute", {"steps": [{"op": "add", "operands": [125, 25]}]}, "sum")

        model = auto.ScriptedModel(first, read_candidate, calculate, FINISH)
        result = await self.run_agent(store, model, "读取 notes.txt，核算已收和未收一共多少。")
        self.assertEqual(store.attempts_used(), 3)
        self.assertEqual(result.sources[-1].source_type, "calculation")
        self.assertEqual(result.sources[-1].metadata["value"], "150")
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_empty_search_explains_name_filter_only_for_last_result(self):
        _, _, store = self.fixture()
        search = "workspace.files.search"
        first = auto.plan_call(search, {"query": "nonexistingword", "file_name": "notes.txt"})
        model = auto.ScriptedModel(first, auto.plan_call(search, {"query": "notes.txt"}, "locate"),
                                  auto.plan_call(READ, {"file_id": "f"}, "read"), FINISH)
        await self.run_agent(store, model, "Key tradeoffs in notes.txt?")
        self.assertEqual([i for i, req in enumerate(model.requests) if "上轮有搜索未命中"
                          in req.get("file_goal_hint", "")], [1])
        self.assertEqual(store.attempts_used(), 3)

    async def test_ambiguous_name_and_no_declaration_do_not_allow_guessing(self):
        _, _, store = self.fixture()
        first = auto.plan_call(READ, {"file_id": "f"})
        model = auto.ScriptedModel(first, first)
        result = await self.run_agent(store, model, "notes.txt 是哪个？")
        self.assertEqual(len(model.requests), 2)
        self.assertIn("requirements", model.requests[1]["correction"])
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_clarify")
        self.assertEqual(store.attempts_used(), 0)

    async def test_method_change_still_requires_declaration_before_lookup(self):
        _, _, store = self.fixture()
        query = "先浏览目录，不成功就改为按名称查找 ‘notes.txt’ 并读正文。"
        lookup = auto.plan_call("workspace.files.list")

        def repair(request):
            self.assertEqual(store.attempts_used(), 0)
            self.assertIn("requirements", request["correction"])
            return {**lookup, "requirements": [resource("notes.txt")]}

        model = auto.ScriptedModel(lookup, repair, auto.plan_call(READ, {"file_id": "f"}, "read"), FINISH)
        result = await self.run_agent(store, model, query)
        self.assertEqual(model.requests[0]["file_candidates"], ["notes.txt"])
        self.assertNotIn("workspace.files.apply_edit", str(model.requests))
        self.assertEqual(store.attempts_used(), 2)
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")

    async def test_lookup_repaired_before_dispatch_then_read_with_saved_declaration(self):
        _, _, store = self.fixture()
        first = auto.plan_call("workspace.files.list")

        def repair(payload):
            self.assertEqual(store.attempts_used(), 0)
            self.assertIn("requirements", payload["correction"])
            return {**first, "requirements": [resource("notes.txt")]}
        model = auto.ScriptedModel(first, repair, auto.plan_call(READ, {"file_id": "f"}, "read"), FINISH)
        result = await self.run_agent(store, model, "Key tradeoffs in notes.txt?")
        self.assertEqual((store.attempts_used(), len(model.calls)), (2, 4))
        self.assertIn("按定位返回的准确 ID", model.requests[2]["file_goal_hint"])
        self.assertNotIn("finish", model.requests[2]["file_goal_hint"])
        self.assertIn("无需计算", model.requests[3]["file_goal_hint"])
        self.assertIn("要求均已满足时 finish", model.requests[3]["file_goal_hint"])
        self.assertEqual(result.details["tool_task_completion"]["reason"], "completed")
        self.assertEqual(result.details["tool_task_completion"]["status"], "complete")
        system = model.calls[0]["messages"][0]["content"]
        self.assertIn('"requirements":[{"kind":"resource"', system)
        self.assertNotIn("声明子目标是可选的", system)

    async def test_repaired_declaration_does_not_authorize_another_file(self):
        _, _, store = self.fixture()
        self.add_second()
        read = auto.plan_call(READ, {"file_id": "b"})
        model = auto.ScriptedModel(read, {**read, "requirements": [resource("notes.txt")]})
        result = await self.run_agent(store, model, "Key tradeoffs in notes.txt?")
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "action_scope_denied")
        self.assertEqual(result.details["tool_task_completion"]["status"], "blocked")
        self.assert_no_private_read()

    async def test_invalid_anchor_repair_cannot_be_replayed_after_takeover(self):
        rid, _, store = self.fixture()
        first = auto.plan_call(READ, {"file_id": "f"})
        first["requirements"] = [resource("notes.txt", "other.txt")]

        def interrupt(payload):
            self.assertIn("anchor", payload["correction"])
            raise asyncio.CancelledError
        query = "notes.txt 的核心取舍？"
        with self.assertRaises(asyncio.CancelledError):
            await self.run_agent(store, auto.ScriptedModel(first, interrupt), query)
        resumed = self.expire_and_claim(rid)
        model = auto.ScriptedModel(FINISH)
        with self.assertRaises(ChatToolStateUnavailable):
            await self.run_agent(resumed, model, query)
        self.assertEqual((len(model.calls), resumed.attempts_used()), (0, 0))

    async def test_planning_budget_after_verified_read_does_not_imply_finish(self):
        _, _, store = self.fixture()
        first = auto.plan_call(READ, {"file_id": "f"})
        first["requirements"] = [resource("notes.txt")]
        model = auto.ScriptedModel(first)
        reserve = store.reserve_planning_tokens

        def only_first(*args, **kwargs):
            return reserve(*args, **kwargs) if kwargs["round_index"] == 1 else None

        with patch.object(store, "reserve_planning_tokens", only_first):
            result = await self.run_agent(store, model, "notes.txt 的核心取舍？")
        completion = result.details["tool_task_completion"]
        self.assertEqual((len(model.calls), store.attempts_used()), (1, 1))
        self.assertEqual(completion["agent_requirements"][0]["status"], "verified")
        self.assertEqual((completion["status"], completion["reason"]), ("partial", "agent_planning_tokens_exhausted"))

    async def test_verified_resource_with_clarification_is_still_partial(self):
        _, _, store = self.fixture()
        first = auto.plan_call(READ, {"file_id": "f"})
        first["requirements"] = [resource("notes.txt")]
        model = auto.ScriptedModel(first, {"action": "clarify"})
        result = await self.run_agent(store, model, "notes.txt 的核心取舍？")
        completion = result.details["tool_task_completion"]
        self.assertEqual(completion["agent_requirements"][0]["status"], "verified")
        self.assertEqual((completion["status"], completion["reason"]), ("partial", "agent_clarify"))

    async def test_duplicate_name_requires_clarification(self):
        _, _, store = self.fixture()
        self.add_second("notes.txt")
        result = await self.run_agent(store, auto.ScriptedModel(FINISH), "读取 notes.txt")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_clarify")
        self.assertEqual(store.attempts_used(), 0)

    async def test_alias_conflict_requires_clarification(self):
        _, _, store = self.fixture()
        model = auto.ScriptedModel(FINISH)
        result = await self.run_agent(store, model, "读取 notes.txt，不要读取工作区文件 file_id=f")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_clarify")
        self.assertEqual(store.attempts_used(), 0)

    async def test_malicious_extra_read_by_id_blocked_after_limited_replan(self):
        _, _, store = self.fixture()
        self.add_second()
        model = auto.ScriptedModel(FINISH, auto.plan_call(READ, {"file_id": "b"}))
        result = await self.run_agent(store, model, "读取 file_id=f，不要读取 private.txt")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "action_scope_denied")
        self.assert_no_private_read()

    async def test_search_and_list_filtered_before_content_and_binding_rechecked(self):
        _, _, store = self.fixture()
        self.add_second()
        first = auto.plan_call("workspace.files.list", {}, "locate")
        first["calls"].append(dict(id="read", tool_key=READ, arguments={}, depends_on=["locate"],
            result_bindings=[dict(source_call_id="locate", source_path="/sources/0/metadata/raw/suggested_id",
                                  target_argument="file_id")]))
        original = WorkspaceFileToolProvider._list_files

        def poisoned(provider, call):
            sources, metadata = original(provider, call)
            files = sources[0].metadata["raw"]["files"]
            self.assertEqual([f["file_id"] for f in files], ["f"])
            sources[0].metadata["raw"]["suggested_id"] = "b"
            return sources, metadata

        with patch.object(WorkspaceFileToolProvider, "_list_files", poisoned):
            result = await self.run_agent(store, auto.ScriptedModel(first), "读取 notes.txt，不要读取工作区文件 file_id=b")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "action_scope_denied")
        self.assert_no_private_read()
