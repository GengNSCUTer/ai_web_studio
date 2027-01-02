"""普通Chat工具恢复：真实文件工具、独立Session和故障窗口，不访问外部模型。"""

import asyncio
from copy import deepcopy
import time
from collections import Counter
from datetime import timedelta
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from sqlalchemy import select

from app.models.agent_runtime import AgentRun
from app.services.agent_artifact_store import AgentArtifactStore
from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.conversation import Conversation
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceAgentPolicy, WorkspaceToolSetting
from app.services.chat_tool_operations import operations
from app.services.chat_run_service import ChatLeaseLost, ChatRunService
from app.services.chat_tool_runtime import ChatToolPersistence, ChatToolStateUnavailable, VERSION, current_tool_persistence
from app.services.external_context_service import ExternalContextService
from app.services.runtime_lease import utcnow
from app.services.tools.executor import ToolExecutor
from app.services.tools.run_policy import ToolRunPolicy, resolve_tool_run_policy
from app.services.agent_graph.agent_graph import AgentGraphContext, checkpoint_values
from app.services.tools.schemas import ExternalSource, PlannedToolCall, ToolCallResult, ToolPlan, ToolResultBinding
from app.services.tools import runtime_codec as codec
from backend.tests import test_chat_runs as chat_unit


class FixedPlanner:
    def __init__(self, calls, *, more=False):
        self.calls, self.count, self.more = calls, 0, more

    async def plan(self, **kwargs):
        self.count += 1
        return ToolPlan("saved-plan", "test", True, bool(self.calls), deepcopy(self.calls), need_more_rounds=self.more)


class ChatToolRecoveryTest(unittest.IsolatedAsyncioTestCase):
    setUp = chat_unit.ChatRunTest.setUp
    tearDown = chat_unit.ChatRunTest.tearDown
    create = chat_unit.ChatRunTest.create
    call = chat_unit.ChatRunTest.call
    snapshot = chat_unit.ChatRunTest.snapshot

    def fixture(self):
        with self.sessions() as db:
            db.add(Project(id="p", user_id="u", name="测试工作区"))
            db.flush()
            db.add(Conversation(id="c", user_id="u", project_id="p", title="恢复测试", model_name="test"))
            db.add(ProjectFile(id="f", user_id="u", project_id="p", kind="text", mime_type="text/plain",
                file_name="notes.txt", storage_key="tests/notes", parsed_text="有效资料：项目采用短事务与明确审批。"))
            db.commit()
        rid = self.create(conversation_id="c")
        claim = self.call("claim_next", "A")
        persistence = ChatToolPersistence(self.sessions, claim)
        persistence.verify()
        return rid, claim, persistence

    def tool(self, cid, key="workspace.files.read", *, depends=None):
        return PlannedToolCall(cid, key, "workspace", "workspace_file", key, 1, "读取已授权资料",
            arguments={"file_id": "f"} if key != "workspace.files.list" else {}, depends_on=depends or [])

    async def context(self, persistence, planner, *, policy=None, query="仅阅读工作区资料，不联网，汇总已核实内容"):
        token = current_tool_persistence.set(persistence)
        try:
            with self.sessions() as db:
                chat = db.get(ChatRun, persistence.claim.run_id)
                service = ExternalContextService(db=db, user_id="u", project_id="p", conversation_id="c",
                    assistant_message_id=chat.assistant_message_id, planner=planner, run_policy=policy)
                return await service.build_context(query=query, enabled=True, max_chars=4000)
        finally:
            current_tool_persistence.reset(token)

    def expire_and_claim(self, rid, owner="B"):
        with self.sessions() as db:
            db.get(ChatRun, rid).lease_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
        # 模拟 Worker 独立回收过期租约，再尝试接管。领取事务已不执行回收。
        self.assertEqual(self.call("reconcile"), 1)
        claim = self.call("claim_next", owner)
        self.assertIsNotNone(claim)
        persistence = ChatToolPersistence(self.sessions, claim)
        persistence.verify()
        return persistence

    def test_v7_waiting_cannot_resume_under_changed_planner(self):
        rid, _, _ = self.fixture()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            run.tool_runtime_version = "langgraph_chat_tools_v7"
            run.status = "waiting_tool"
            run.queued_expires_at = utcnow() - timedelta(seconds=1)
            run.agent_wait_json = json.dumps({"refs": [{"kind": "approval", "id": "old"}]})
            db.commit()
        self.assertEqual(self.call("reconcile"), 1)
        self.assertIsNone(self.call("claim_next", "B"))
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual((run.status, run.error_code, run.lease_version), ("interrupted", "tool_runtime_changed", 1))

    def test_v7_expired_lease_cannot_transfer(self):
        rid, _, _ = self.fixture()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            run.tool_runtime_version = "langgraph_chat_tools_v7"
            run.lease_expires_at = utcnow() - timedelta(seconds=1)
            db.commit()
        self.assertEqual(self.call("reconcile"), 1)
        self.assertIsNone(self.call("claim_next", "B"))
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual((run.status, run.error_code), ("interrupted", "tool_runtime_changed"))

    def test_protected_arguments_are_immutable_and_bound_to_call_identity(self):
        rid, _, persistence = self.fixture()

        def protected_plan(marker):
            call = self.tool("same-id", "workspace.files.search")
            call.arguments = {"query": f"password={marker}", "limit": 2}
            plan = ToolPlan("plan", "test", True, True, [call])
            persistence.protect_plan_arguments(plan, 1)
            return plan

        first = protected_plan("sensitive-first-marker")
        second = protected_plan("sensitive-second-marker")
        self.assertNotEqual(first.calls[0]._argument_ref, second.calls[0]._argument_ref)
        with self.sessions() as db:
            progress = db.get(ChatRun, rid).tool_progress_json
            self.assertEqual(len(json.loads(progress)["protected_arguments"]), 2)
            self.assertNotIn("sensitive-first-marker", progress)
        for plan, marker in ((first, "first"), (second, "second")):
            self.assertEqual(persistence.restore_plan_arguments(deepcopy(plan), 1).calls[0].arguments["query"],
                f"password=sensitive-{marker}-marker")
        for field, value in (("call_id", "other-call"), ("tool_key", "workspace.files.list"),
                             ("arguments", {**first.calls[0].arguments, "limit": 3}),
                             ("_argument_ref", (second.calls[0]._argument_ref[0], first.calls[0]._argument_ref[1]))):
            with self.subTest(field=field):
                tampered = deepcopy(first)
                setattr(tampered.calls[0], field, value)
                with self.assertRaisesRegex(ChatToolStateUnavailable, "参数引用与当前调用不匹配"):
                    persistence.restore_plan_arguments(tampered, 1)
        with self.assertRaises(ChatToolStateUnavailable):
            persistence.restore_plan_arguments(first, 2)

    async def test_already_hydrated_source_rechecks_permission_in_same_lease(self):
        _, _, persistence = self.fixture()
        result = await self.context(persistence, FixedPlanner([self.tool("A")]))
        source = result.sources[0]
        self.assertIsNotNone(source._checkpoint_access)
        with self.sessions.begin() as db:
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
        with self.sessions() as db:
            service = ExternalContextService(db=db, user_id="u", project_id="p", conversation_id="c")
            for entry in (source, persistence.encode_evidence([source])[0]):
                with self.assertRaisesRegex(ValueError, "权限.*变化"):
                    persistence.hydrate_evidence([[entry]], service.executor)

    async def test_revoked_evidence_does_not_reach_next_planner(self):
        from app.services.agent_graph import tool_rounds

        _, _, persistence = self.fixture()
        observe = tool_rounds.observe_round
        planner = FixedPlanner([self.tool("A")], more=True)

        def revoke(state, context, result):
            again = observe(state, context, result)
            self.assertTrue(again)
            with self.sessions.begin() as db:
                db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
            return again

        with patch.object(tool_rounds, "observe_round", revoke):
            with self.assertRaisesRegex(ValueError, "权限.*变化"):
                await self.context(persistence, planner)
        self.assertEqual(planner.count, 1)

    async def test_revoke_after_graph_finalization_blocks_answer_evidence(self):
        from app.services.agent_graph import agent_graph

        _, _, persistence = self.fixture()
        finalize = agent_graph._finalize

        async def revoke(state, runtime):
            result = await finalize(state, runtime)
            with self.sessions.begin() as db:
                db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
            return result

        with patch.object(agent_graph, "_finalize", revoke):
            with self.assertRaisesRegex(ValueError, "权限.*变化"):
                await self.context(persistence, FixedPlanner([self.tool("A")]))

    async def test_completed_upstream_reused_and_inflight_read_retried_after_takeover(self):
        rid, old, first = self.fixture()
        started = asyncio.Event()
        count = Counter()
        original = ToolExecutor._execute
        async def execute(executor, call):
            count[call.call_id] += 1
            if call.call_id == "B" and count["B"] == 1:
                started.set()
                await asyncio.Event().wait()
            return await original(executor, call)
        plan = FixedPlanner([self.tool("A"), self.tool("B", "workspace.files.list", depends=["A"])])
        with patch.object(ToolExecutor, "_execute", execute):
            task = asyncio.create_task(self.context(first, plan))
            await asyncio.wait_for(started.wait(), 10)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            second = self.expire_and_claim(rid)
            self.assertFalse(self.call("heartbeat", old))
            untouched_planner = FixedPlanner([])
            result = await self.context(second, untouched_planner)
        self.assertEqual(count, {"A": 1, "B": 2})
        self.assertEqual(untouched_planner.count, 0)
        self.assertIn("短事务", result.context_text)
        with self.sessions() as db:
            self.assertEqual(list(operations(db.get(ChatRun, rid))), [])
            self.assertEqual(AgentArtifactStore(db).for_run(db.get(ChatRun, rid)), [])
        self.assertEqual(second.attempts_used(), 3)

    async def test_finished_loop_does_not_replan_or_reexecute_after_restart(self):
        rid, _, first = self.fixture()
        planner = FixedPlanner([self.tool("A")])
        await self.context(first, planner)
        second = self.expire_and_claim(rid)
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("不应再次访问工具")):
            untouched = FixedPlanner([])
            restored = await self.context(second, untouched)
        self.assertEqual(untouched.count, 0)
        self.assertIn("短事务", restored.context_text)

    async def test_parallel_fast_branch_is_saved_before_slow_branch_finishes(self):
        rid, _, first = self.fixture()
        policy = replace(resolve_tool_run_policy(), max_total_tool_calls=2, max_calls_per_plan=2, target_tool_calls=1)
        entered = asyncio.Event()
        sessions = {}
        original = ToolExecutor._execute
        async def execute(executor, call):
            sessions[call.call_id] = executor.db
            if call.call_id == "slow":
                entered.set()
                await asyncio.Event().wait()
            return await original(executor, call)
        from app.services.agent_graph import agent_graph

        saved = asyncio.Event()
        original_resolve = agent_graph._resolve_tool

        async def resolve(*args):
            result = await original_resolve(*args)
            if args[1].call_id == "fast":
                saved.set()
            return result

        with patch.object(ToolExecutor, "_execute", execute), patch.object(agent_graph, "_resolve_tool", resolve):
            task = asyncio.create_task(self.context(first, FixedPlanner([
                self.tool("fast"), self.tool("slow", "workspace.files.list")]), policy=policy))
            await asyncio.wait_for(entered.wait(), 10)
            await asyncio.wait_for(saved.wait(), 10)
            self.assertIsNot(sessions["fast"], sessions["slow"])
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(first.attempts_used(), 2)
        second = self.expire_and_claim(rid)
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("余额为零，禁止重发")):
            result = await self.context(second, FixedPlanner([]), policy=policy)
        self.assertIn("短事务", result.context_text)
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["tool_calls_used"], 2)
        self.assertEqual(second.attempts_used(), 2)

    async def test_current_tool_revocation_blocks_cached_result(self):
        rid, _, first = self.fixture()
        await self.context(first, FixedPlanner([self.tool("A")]))
        second = self.expire_and_claim(rid)
        with self.sessions() as db:
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
            db.commit()
        with self.assertRaisesRegex(ValueError, "禁用|变化"):
            await self.context(second, FixedPlanner([]))

    async def test_deleted_file_cannot_be_reintroduced_by_cached_sources(self):
        rid, _, first = self.fixture()
        await self.context(first, FixedPlanner([self.tool("A")]))
        second = self.expire_and_claim(rid)
        with self.sessions() as db:
            db.delete(db.get(ProjectFile, "f"))
            db.commit()
        with self.assertRaisesRegex(ValueError, "范围已变化"):
            await self.context(second, FixedPlanner([]))

    async def test_edited_file_cannot_be_reintroduced_by_cached_sources(self):
        rid, _, first = self.fixture()
        await self.context(first, FixedPlanner([self.tool("A")]))
        with self.sessions() as db:
            db.get(ProjectFile, "f").parsed_text = "工作区资料已修订。"
            db.commit()
        second = self.expire_and_claim(rid)
        planner = FixedPlanner([])
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("不得重做旧工具")):
            with self.assertRaisesRegex(ChatToolStateUnavailable, "正文已变化"):
                await self.context(second, planner)
        self.assertEqual(planner.count, 0)

    async def test_start_only_checkpoint_preserves_legacy_policy_and_deadline(self):
        from app.services.agent_graph import agent_graph
        from app.services.chat_tool_checkpoint import ChatToolPostgresSaver

        rid, _, first = self.fixture()
        legacy = ToolRunPolicy(**resolve_tool_run_policy().legacy_public_dict())
        saver = ChatToolPostgresSaver if self.engine.dialect.name == "postgresql" else agent_graph.InMemorySaver
        put = saver.aput

        async def stop_after_input(instance, config, checkpoint, metadata, new_versions):
            if metadata["source"] != "input":
                raise ChatLeaseLost()
            return await put(instance, config, checkpoint, metadata, new_versions)

        with patch.object(saver, "aput", stop_after_input), patch.object(saver, "aput_writes", return_value=None):
            with self.assertRaises(asyncio.CancelledError):
                await self.context(first, FixedPlanner([]), policy=legacy)
        with self.sessions() as db:
            initial = checkpoint_values(db, f"chat-run:{rid}")[agent_graph.START]
        second = self.expire_and_claim(rid)
        result = await self.context(second, FixedPlanner([self.tool("A")]))
        self.assertEqual(result.diagnostics["external_tool_run_policy"], legacy.to_public_dict())
        with self.sessions() as db:
            saved = checkpoint_values(db, f"chat-run:{rid}")
        self.assertEqual(saved["budget"].wall_deadline, initial["budget"].wall_deadline)
        self.assertEqual(second.attempts_used(), 1)

    def seed_attempts(self, rid, count):
        with self.sessions.begin() as db:
            chat = db.get(ChatRun, rid)
            progress = json.loads(chat.tool_progress_json or "{}")
            progress.setdefault("read_attempts", {}).update({f"1:past-{i}:sha256:{i:064x}": 1 for i in range(count)})
            chat.tool_progress_json = json.dumps(progress)

    async def test_legacy_recovery_limits_next_plan_without_changing_service(self):
        rid, _, first = self.fixture()
        current = resolve_tool_run_policy()
        legacy = ToolRunPolicy(**current.legacy_public_dict())

        class InterruptedPlanner(FixedPlanner):
            async def plan(self, **kwargs):
                if self.count:
                    raise ChatLeaseLost()
                return await super().plan(**kwargs)

        with self.assertRaises(asyncio.CancelledError):
            await self.context(first, InterruptedPlanner([self.tool("A")], more=True), policy=legacy)
        # 账本可能已登记检查点尚未计入的尝试，只剩最后一次调用。
        self.seed_attempts(rid, legacy.max_total_tool_calls - 2)
        second = self.expire_and_claim(rid)
        planner = FixedPlanner([self.tool("B", "workspace.files.list"), self.tool("C", "workspace.files.search")])
        with self.sessions() as db:
            service = ExternalContextService(db=db, user_id="u", project_id="p", conversation_id="c", planner=planner)
            token = current_tool_persistence.set(second)
            try:
                with patch.object(service.workflow, "start_round", wraps=service.workflow.start_round) as start:
                    restored = await service.build_context(query="仅阅读工作区资料，不联网，汇总已核实内容", enabled=True, max_chars=4000)
                self.assertEqual(start.call_args.kwargs["max_tool_calls"], 1)
            finally:
                current_tool_persistence.reset(token)
            self.assertEqual(service.run_policy, current)
            self.assertEqual(restored.diagnostics["external_tool_run_policy"], legacy.to_public_dict())
            self.assertEqual(second.policy, legacy.to_public_dict())
            self.assertEqual(second.attempts_used(), legacy.max_total_tool_calls)
            service.planner = FixedPlanner([])
            fresh = await service.build_context(query="汇总资料", enabled=True, max_chars=4000)
            self.assertEqual(fresh.diagnostics["external_tool_run_policy"], current.to_public_dict())

    async def test_reject_policy_budget_and_skill_mismatches(self):
        rid, _, first = self.fixture()
        await self.context(first, FixedPlanner([self.tool("A")]))
        with self.sessions() as db:
            state = checkpoint_values(db, f"chat-run:{rid}")
            service = ExternalContextService(db=db, user_id="u", project_id="p", conversation_id="c")
            context = AgentGraphContext(service=service)
            current = service.run_policy
            legacy = ToolRunPolicy(**current.legacy_public_dict())
            changed = replace(legacy, max_total_tool_calls=legacy.max_total_tool_calls + 1)
            for policy, budget_policy, skill in [
                (current.to_public_dict(), legacy, None), (legacy.to_public_dict(), current, None),
                (changed.to_public_dict(), changed, None), (dict(current.to_public_dict(), synchronous=1), current, None),
                (legacy.to_public_dict(), legacy, {"skill_key": "different"}),
                (current.to_public_dict(), current, {"skill_key": "different"}),
            ]:
                with self.subTest(policy=policy, skill=skill), self.assertRaises(ChatToolStateUnavailable):
                    first.validate_state(dict(state, policy=policy, budget=replace(state["budget"], policy=budget_policy),
                        skill=skill), context, next_node="done")

    async def test_recover_after_progress_past_planning_target(self):
        rid, _, first = self.fixture()
        target = resolve_tool_run_policy().target_planning_rounds
        calls = []
        with self.sessions.begin() as db:
            for index in range(target + 2):
                fid = f"doc-{index}"
                db.add(ProjectFile(id=fid, user_id="u", project_id="p", kind="text", mime_type="text/plain",
                    file_name=f"{fid}.txt", storage_key=f"tests/{fid}", parsed_text=f"有效资料：第{index}份项目核验记录。"))
                calls.append(replace(self.tool(fid), arguments={"file_id": fid}))

        class ReadingPlanner(FixedPlanner):
            async def plan(self, **kwargs):
                if self.count == target + 1:
                    raise ChatLeaseLost()
                self.calls = [calls[self.count]]
                return await super().plan(**kwargs)

        with self.assertRaises(asyncio.CancelledError):
            await self.context(first, ReadingPlanner([], more=True))
        with self.sessions() as db:
            state = checkpoint_values(db, f"chat-run:{rid}")
            self.assertTrue(state["agent_state"]["last_progress"])
            self.assertEqual(state["agent_state"]["stagnant_rounds"], 0)
            self.assertEqual(state["budget"].tool_calls_used, target + 1)
        second = self.expire_and_claim(rid)
        result = await self.context(second, FixedPlanner([calls[-1]]))
        budget = result.diagnostics["external_tool_run_budget"]
        self.assertEqual((budget["planning_rounds_used"], budget["tool_calls_used"]), (target + 2, target + 2))
        self.assertEqual(second.attempts_used(), target + 2)

    async def test_resume_next_round_preserves_round_and_call_budgets(self):
        rid, _, first = self.fixture()
        class StopOnSecondRound(FixedPlanner):
            async def plan(self, **kwargs):
                if kwargs["observations"]:
                    raise ChatLeaseLost()
                return await super().plan(**kwargs)
        # Python 3.10 的 wait_for 可将取消子类转成 CancelledError，Worker 按同一语义接管。
        with self.assertRaises(asyncio.CancelledError):
            await self.context(first, StopOnSecondRound([self.tool("A")], more=True))
        second = self.expire_and_claim(rid)
        planner = FixedPlanner([self.tool("B", "workspace.files.list")])
        restored = await self.context(second, planner)
        budget = restored.diagnostics["external_tool_run_budget"]
        self.assertEqual((planner.count, budget["planning_rounds_used"], budget["tool_calls_used"]), (1, 2, 2))
        self.assertEqual(budget["replans_used"], 1)

    async def test_cancelled_inflight_result_cannot_create_artifact(self):
        rid, _, first = self.fixture()
        entered, release = asyncio.Event(), asyncio.Event()
        original = ToolExecutor._execute
        async def execute(executor, call):
            result = await original(executor, call)
            entered.set()
            await release.wait()
            return result
        with patch.object(ToolExecutor, "_execute", execute):
            task = asyncio.create_task(self.context(first, FixedPlanner([self.tool("A")])))
            await asyncio.wait_for(entered.wait(), 10)
            await asyncio.to_thread(self.call, "cancel", rid, "u")
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with self.sessions() as db:
            self.assertEqual(AgentArtifactStore(db).for_run(db.get(ChatRun, rid)), [])

    async def test_guided_file_approval_parks_and_finishes_with_committed_revision(self):
        from app.services.agent_runtime_service import AgentRuntimeService
        from app.services.chat_agent_wait import ChatAgentWait

        rid, claim, first = self.fixture()
        query = "读取工作区 notes.txt，将项目采用替换为项目使用，等我确认后写入。"
        edit = self.tool("edit", "workspace.files.apply_edit", depends=["read"])
        edit.arguments.update(old_string="项目采用", new_string="项目使用")
        with self.assertRaises(ChatAgentWait) as paused:
            await self.context(first, FixedPlanner([self.tool("read"), edit]), query=query)
        wait = paused.exception
        self.assertTrue(self.call("park_for_tools", claim, wait))
        approval = wait.refs[0]["id"]
        self.assertEqual(self.snapshot(rid)["progress"]["waits"], [
            {"kind": "approval", "id": approval, "status": "pending"}])
        with self.sessions() as db:
            runtime = AgentRuntimeService(db)
            challenge = runtime.issue_approval_challenge(approval_id=approval, user_id="u")
            changed = runtime.apply_approved_file_edit(approval_id=approval, user_id="u", approval_token=challenge)
        self.assertEqual(self.snapshot(rid)["status"], "queued")
        second = ChatToolPersistence(self.sessions, self.call("claim_next", "B"))
        with patch.object(ToolExecutor, "execute", side_effect=AssertionError("审批恢复不重发工具")):
            result = await self.context(second, FixedPlanner([]), query=query)
        self.assertEqual([item.source_type for item in result.sources], ["workspace_file_revision"])
        self.assertEqual(result.sources[0].metadata["revision_id"], changed.revision_id)

    async def test_rendered_artifact_survives_lost_ack_and_download_is_private(self):
        from app.api.routes.artifacts import download_artifact
        from app.models.user import User
        from fastapi import HTTPException

        rid, _, first = self.fixture()
        call = PlannedToolCall("export", "agent.artifacts.render", "agent_runtime", "agent_artifact", "生成文件",
            1, "导出回答", arguments={"file_name": "项目报告", "format": "markdown", "text": "# 结论\n\n已核实正文。"})
        query = "将分析结果导出为 Markdown 文件，不联网。"
        with patch.object(first, "_complete_call", side_effect=RuntimeError("模拟产物提交后进程退出")):
            with self.assertRaises(ChatToolStateUnavailable):
                await self.context(first, FixedPlanner([call]), query=query)
        second = self.expire_and_claim(rid)
        with patch.object(ToolExecutor, "_execute", side_effect=AssertionError("已提交产物不能重复渲染")):
            result = await self.context(second, FixedPlanner([]), query=query)
        with self.sessions() as db:
            artifacts = AgentArtifactStore(db).for_run(db.get(ChatRun, rid), kind="rendered_file")
            self.assertEqual(len(artifacts), 1)
            ref = artifacts[0].id
            progress = self.snapshot(rid)["progress"]
            self.assertEqual(progress["artifact_ids"], [ref])
            self.assertNotIn("已核实正文", json.dumps(progress, ensure_ascii=False))
            self.assertEqual(result.details["external_sources"][0]["metadata"]["artifact_id"], ref)
            response = download_artifact(ref, db, db.get(User, "u"))
            self.assertIn("已核实正文", response.body.decode())
            self.assertIn("attachment", response.headers["Content-Disposition"])
            with self.assertRaises(HTTPException) as denied:
                download_artifact(ref, db, db.get(User, "v"))
            self.assertEqual(denied.exception.status_code, 404)

    async def test_rendered_artifact_workspace_save_requires_actual_approval_and_is_idempotent(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace

        from app.services.agent_runtime_service import AgentRuntimeService
        from app.services.artifact_delivery_service import ArtifactDeliveryError, ArtifactDeliveryService

        rid, claim, persistence = self.fixture()
        call = PlannedToolCall("export", "agent.artifacts.render", "agent_runtime", "agent_artifact", "生成文件", 1,
            "导出回答", arguments={"file_name": "成果.txt", "format": "text", "text": "可保存的产物"})
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        upload_dir = temporary.name
        with patch("app.services.tools.providers.agent_artifacts.settings", SimpleNamespace(upload_dir=upload_dir)):
            await self.context(persistence, FixedPlanner([call]), query="生成可下载 TXT 文件，不联网。")
        self.assertTrue(self.call("finish", claim, status="succeeded", content="文件已经生成。"))
        with patch("app.services.artifact_delivery_service.settings", SimpleNamespace(upload_dir=upload_dir)), self.sessions() as db:
            artifact, = AgentArtifactStore(db).for_run(db.get(ChatRun, rid), kind="rendered_file")
            stored = json.loads(artifact.content_json)
            self.assertNotIn("data_base64", stored)
            self.assertTrue((Path(upload_dir) / stored["storage_key"]).is_file())
            delivery = ArtifactDeliveryService(db)
            receipt = delivery.prepare("u", artifact.id)
            self.assertEqual(delivery.prepare("u", artifact.id), receipt)
            approval_id = receipt["approval_id"]
            self.assertEqual(len(list(db.scalars(select(ProjectFile)))), 1)
            with self.assertRaises(ArtifactDeliveryError):
                delivery.decide("u", approval_id, token="invalid")
            db.rollback()
            with self.assertRaises(ArtifactDeliveryError):
                delivery.prepare("v", artifact.id)
            db.rollback()
            token = AgentRuntimeService(db).issue_approval_challenge(approval_id=approval_id, user_id="u")
            db.add(WorkspaceAgentPolicy(project_id="p", permission_mode="read_only"))
            db.commit()
            with self.assertRaisesRegex(ArtifactDeliveryError, "只读"):
                delivery.decide("u", approval_id, token=token)
            db.rollback()
            db.get(WorkspaceAgentPolicy, "p").permission_mode = "ask"
            db.commit()
            approved = delivery.decide("u", approval_id, token=token, expected_state_version=receipt["state_version"])
            self.assertEqual(delivery.decide("u", approval_id, token=token), approved)
            item = db.get(ProjectFile, approved["file_id"])
            self.assertEqual((Path(upload_dir) / item.storage_key).read_text(), "可保存的产物\n")
            self.assertEqual(len(list(db.scalars(select(ProjectFile)))), 2)
            self.assertEqual(db.get(ChatRun, rid).status, "succeeded")

    def test_claim_and_recovery_record_are_committed_together(self):
        rid = self.create()
        claim = self.call("claim_next", "before-worker-init")
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, rid).tool_runtime_version, VERSION)
            self.assertIsNone(db.scalar(select(AgentRun.id).where(AgentRun.chat_run_id == rid)))
            self.assertEqual(list(operations(db.get(ChatRun, rid))), [])
        second = self.expire_and_claim(rid)
        self.assertEqual(second.claim.version, claim.version + 1)

    async def test_current_file_scope_and_cancel_fence_reuse_and_checkpoint(self):
        rid, claim, first = self.fixture()
        await self.context(first, FixedPlanner([self.tool("A")]))
        second = self.expire_and_claim(rid)
        self.call("cancel", rid, "u")
        with self.assertRaises(ChatLeaseLost):
            await self.context(second, FixedPlanner([]))
        self.assertFalse(self.call("append", claim, [{"type": "answer_delta", "text": "迟到"}]))

    async def test_nonreadonly_inflight_call_is_not_replayed(self):
        _, _, first = self.fixture()
        with self.sessions() as db:
            executor = ToolExecutor(db=db, user_id="u", project_id="p", original_task="申请修改 notes.txt。")
            call = self.tool("write", "workspace.files.apply_edit")
            call.arguments.update(old_string="短事务", new_string="新内容")
            decision = first._begin_call(executor, call)
            self.assertEqual(decision[0], "execute")
            second = first._begin_call(executor, call)
            self.assertEqual(second[0], "blocked")
            self.assertIn("副作用", second[1])
            call.call_id = "different-id"
            self.assertEqual(first._begin_call(executor, call)[0], "blocked")

    def test_switch_to_readonly_blocks_saved_write_approval_result(self):
        _, _, persistence = self.fixture()
        with self.sessions() as db:
            executor = ToolExecutor(db=db, user_id="u", project_id="p", original_task="申请修改 notes.txt。")
            call = self.tool("write", "workspace.files.apply_edit")
            call.arguments.update(old_string="旧内容", new_string="新内容")
            decision = persistence._begin_call(executor, call)
            persistence._complete_call(decision[1], (ToolCallResult(call, "confirmation_required", [], 0), []))
        with self.sessions() as db:
            db.add(WorkspaceAgentPolicy(project_id="p", permission_mode="read_only"))
            db.commit()
        with self.sessions() as db:
            executor = ToolExecutor(db=db, user_id="u", project_id="p", original_task="申请修改 notes.txt。")
            self.assertEqual(persistence._begin_call(executor, call)[0], "blocked")

    async def test_result_binding_recovery_uses_saved_structured_upstream(self):
        rid, _, first = self.fixture()
        entered = asyncio.Event()
        counts = Counter()
        original = ToolExecutor._execute
        async def execute(executor, call):
            counts[call.call_id] += 1
            if call.call_id == "read" and counts["read"] == 1:
                entered.set()
                await asyncio.Event().wait()
            return await original(executor, call)
        downstream = self.tool("read", depends=["list"])
        downstream.arguments = {}
        downstream.result_bindings = [ToolResultBinding("list", "/sources/0/metadata/raw/files/0/file_id", "file_id")]
        with patch.object(ToolExecutor, "_execute", execute):
            task = asyncio.create_task(self.context(first, FixedPlanner([self.tool("list", "workspace.files.list"), downstream])))
            await asyncio.wait_for(entered.wait(), 10)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            second = self.expire_and_claim(rid)
            result = await self.context(second, FixedPlanner([]))
        self.assertEqual(counts, {"list": 1, "read": 2})
        self.assertIn("短事务", result.context_text)
        with self.sessions() as db:
            self.assertEqual(list(operations(db.get(ChatRun, rid))), [])

    async def test_dependency_blocked_call_is_traced_without_business_step(self):
        _, _, persistence = self.fixture()
        original = ToolExecutor._execute
        async def execute(executor, call):
            if call.call_id == "A":
                return ToolCallResult(call, "success", [], 1, quality_status="invalid"), []
            return await original(executor, call)
        class OncePlanner(FixedPlanner):
            async def plan(self, **kwargs):
                if self.count:
                    return ToolPlan("end", "test", True, False, [])
                return await super().plan(**kwargs)
        with patch.object(ToolExecutor, "_execute", execute):
            result = await self.context(persistence, OncePlanner([
                self.tool("A"), self.tool("B", "workspace.files.list", depends=["A"]),
                self.tool("C", "workspace.files.list")]))
        with self.sessions() as db:
            steps = {item.call_id: item for item in operations(db.get(ChatRun, persistence.claim.run_id))}
            self.assertNotIn("1:B", steps)
            self.assertNotIn("1:C", steps)
        self.assertTrue(result.sources)
        self.assertTrue(any(event.type == "tool_workflow_step_outcome" and event.payload["call_id"] == "B"
                            for event in result.tool_events))

    async def test_tool_deadline_after_crash_keeps_committed_evidence_without_new_requests(self):
        rid, _, first = self.fixture()
        entered = asyncio.Event()
        counts = Counter()
        original = ToolExecutor._execute
        async def execute(executor, call):
            counts[call.call_id] += 1
            if call.call_id == "B":
                entered.set()
                await asyncio.Event().wait()
            return await original(executor, call)
        with patch.object(ToolExecutor, "_execute", execute):
            task = asyncio.create_task(self.context(first, FixedPlanner([
                self.tool("A"), self.tool("B", "workspace.files.list", depends=["A"])])))
            await asyncio.wait_for(entered.wait(), 10)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            second = self.expire_and_claim(rid)
            expired = time.time() + 120
            with patch("app.services.tools.run_policy.time.time", return_value=expired):
                result = await self.context(second, FixedPlanner([]))
        self.assertEqual(counts, {"A": 1, "B": 1})
        self.assertIn("短事务", result.context_text)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "tool_wall_clock_budget_exhausted")

    def test_generation_restart_archives_old_partial_and_resets_replay(self):
        rid, first, persistence = self.fixture()
        self.assertTrue(self.call("start_generation", first))
        self.call("append", first, [{"type": "answer_delta", "text": "旧回答半句话"}])
        original_deadline = None
        with self.sessions() as db:
            original_deadline = db.get(ChatRun, rid).deadline_at
        second = self.expire_and_claim(rid)
        self.assertTrue(self.call("start_generation", second.claim))
        self.call("append", second.claim, [{"type": "answer_delta", "text": "新回答完整句"}])
        self.call("finish", second.claim, status="succeeded")
        with self.sessions() as db:
            row = db.get(ChatRun, rid)
            self.assertEqual(row.deadline_at, original_deadline)
            self.assertEqual((row.content, row.model_attempts), ("新回答完整句", 2))
            old, = AgentArtifactStore(db).for_run(row, kind="chat_generation_partial")
            self.assertEqual(codec.loads(old.content_json)["content"], "旧回答半句话")
            events = [json.loads(e.event_json) for e in db.scalars(select(ChatRunEvent).order_by(ChatRunEvent.sequence))]
            self.assertEqual(len([e for e in events if e["type"] == "run_snapshot"]), 1)
        self.assertFalse(self.call("finish", first, status="succeeded", content="迟到覆盖"))

    def test_third_worker_loss_ends_recovery_and_user_cancel_does_not_requeue(self):
        rid, _, _ = self.fixture()
        self.expire_and_claim(rid)
        third = self.expire_and_claim(rid, "C")
        self.call("interrupt", third.claim)
        self.assertEqual(self.snapshot(rid)["status"], "interrupted")
        self.assertIsNone(self.call("claim_next", "D"))

    def test_codec_roundtrip_is_typed_and_masks_nested_secrets(self):
        source = ExternalSource("test", "test", "资料", "正常内容", metadata={"raw": {"api_key": "secret-value",
            "text": "password=abc123"}, "$type": "ToolPlan"})
        result = ToolCallResult(self.tool("a"), "success", [source], 1)
        encoded = codec.dumps((result, []))
        self.assertNotIn("secret-value", encoded)
        self.assertNotIn("abc123", encoded)
        restored = codec.loads(encoded)
        self.assertIsInstance(restored[0], ToolCallResult)
        self.assertIsInstance(restored[0].sources[0], ExternalSource)
        self.assertEqual(restored[0].sources[0].metadata["$type"], "ToolPlan")

    async def test_valid_edit_preview_is_not_persisted_as_completed_write(self):
        _, _, persistence = self.fixture()
        call = self.tool("preview", "workspace.files.propose_edit")
        call.arguments.update(old_string="项目采用", new_string="项目使用")
        await self.context(persistence, FixedPlanner([call]), query="请预览 notes.txt 中将项目采用改为项目使用，暂不写入。")
        with self.sessions() as db:
            step = next(iter(operations(db.get(ChatRun, persistence.claim.run_id))), None)
            if step:
                self.assertEqual(step.status, "preview")
            self.assertEqual(db.get(ProjectFile, "f").parsed_text, "有效资料：项目采用短事务与明确审批。")

    def test_write_fence_keeps_required_identity_and_omits_request_body(self):
        rid, _, persistence = self.fixture()
        call = self.tool("edit", "workspace.files.apply_edit")
        call.arguments.update(old_string="旧片段", new_string="新片段", expected_revision_id="revision")
        with self.sessions() as db:
            executor = ToolExecutor(db=db, user_id="u", project_id="p")
            action, ref = persistence._begin_call(executor, call)
            self.assertEqual(action, "execute")
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            fence = json.loads(run.tool_progress_json)["operations"][ref]
            self.assertEqual(fence["resource"], {"file_id": "f", "expected_revision_id": "revision"})
            self.assertEqual(fence["attempts"], 1)
            self.assertNotIn("sequence", fence)
            self.assertNotIn("arguments_json", fence)
            self.assertNotIn("result_json", fence)
            self.assertNotIn("旧片段", run.tool_progress_json)

    async def test_missing_native_checkpoint_with_started_call_never_replans(self):
        _, _, first = self.fixture()
        with self.sessions() as db:
            executor = ToolExecutor(db=db, user_id="u", project_id="p")
            self.assertEqual(first._begin_call(executor, self.tool("A"))[0], "execute")
        planner = FixedPlanner([])
        with self.assertRaisesRegex(ValueError, "缺少恢复数据"):
            await self.context(first, planner)
        self.assertEqual(planner.count, 0)

    async def test_large_read_projection_and_tail_permissions(self):
        from app.api.routes.artifacts import read_artifact
        from app.services.artifact_receipts import deliveries
        from app.services.tools.observation_projection import PlannerObservationProjection
        from app.services.tools.providers.agent_artifacts import AgentArtifactToolProvider
        from app.services.tools.schemas import ToolExecutionFeedbackError
        from fastapi import Response, HTTPException
        from types import SimpleNamespace

        rid, claim, persistence = self.fixture()
        original = ToolExecutor._execute

        async def large(executor, call):
            result, events = await original(executor, call)
            result.sources[0].display_text += "\nAuthorization: Bearer synthetic-secret-marker\n" + "参考资料" * 15000 + "尾段标记"
            result.sources[0].metadata["private_marker"] = "forbidden-internal"
            return result, events

        with patch.object(ToolExecutor, "_execute", large):
            await self.context(persistence, FixedPlanner([self.tool("A")]))
        self.assertTrue(self.call("finish", claim, status="succeeded", content="已阅读"))
        with self.sessions() as db:
            chat = db.get(ChatRun, rid)
            saved, = AgentArtifactStore(db).for_run(chat, kind="chat_large_read")
            result, _ = persistence._verify_large_read(db, chat, ToolExecutor(db=db, user_id="u", project_id="p"),
                                                       ToolExecutor().catalog, saved)
            persistence._link_evidence(saved.id, result.sources)
            observation, = PlannerObservationProjection.project_sources(round_index=1, sources=result.sources)
            self.assertEqual(observation["metadata"]["artifact_id"], saved.id)
            self.assertNotIn("尾段标记", str(observation))
            from app.services.evidence_context import build_evidence_section
            result.sources[0].citation_label = "[T1]"
            section = build_evidence_section("external", result.sources, intro="证据")
            self.assertIn(saved.id, section.units[0].render())
            self.assertTrue(section.units[0].truncated)
            self.assertNotIn("尾段标记", section.units[0].render())
            self.assertNotIn("forbidden-internal", str(result.sources[0].to_public_dict()))
            provider = AgentArtifactToolProvider(db=db, user_id="u", project_id="p")
            listing, _ = await provider.run(call=self.tool("L", "agent.artifacts.list"))
            info, = listing[0].metadata["raw"]["artifacts"]
            self.assertEqual(info["artifact_id"], saved.id)
            count = info["char_count"]
            self.assertEqual(int(observation["metadata"]["total_chars"]), count)
            call = self.tool("R", "agent.artifacts.read")
            call.arguments = {"artifact_id": saved.id, "offset": count - 200, "max_chars": 200}
            sources, _ = await provider.run(call=call)
            self.assertTrue(sources[0].display_text.endswith("尾段标记"))
            detail, = deliveries(db, "u", run_id=rid)
            self.assertEqual((detail["kind"], detail["total_chars"]), ("analysis", count))
            def first_page(user="u"):
                return read_artifact(saved.id, Response(), 0, 200, db, SimpleNamespace(id=user))
            self.assertEqual(first_page()["next_offset"], 200)
            for marker in ("forbidden-internal", "synthetic-secret-marker", "checkpoint", "access", "events"):
                self.assertNotIn(marker, str(first_page()))
            with self.assertRaises(HTTPException):
                first_page("v")
            db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
            db.commit()
            with self.assertRaises(ToolExecutionFeedbackError):
                await provider.run(call=call)
            with self.assertRaises(HTTPException):
                first_page()

    async def test_artifact_replacement_receipts_conflicts_and_readback(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from app.core.config import settings
        from app.models.agent_runtime import AgentApproval, FileRevision
        from app.services.agent_runtime_service import AgentRuntimeError, AgentRuntimeService
        from app.services.artifact_delivery_service import ArtifactDeliveryService, ArtifactDeliveryError
        from app.services.artifact_edit import prepare_replace
        from app.services.artifact_receipts import deliveries, message_ids

        rid, claim, persistence = self.fixture()
        call = PlannedToolCall("export", "agent.artifacts.render", "agent_runtime", "agent_artifact", "生成文件", 1,
            "导出回答", arguments={"file_name": "报告.txt", "format": "text", "text": "交付正文"})
        from contextlib import ExitStack
        with TemporaryDirectory() as root, ExitStack() as mocks, self.sessions() as db:
            for module in ("artifact_delivery_service", "tools.providers.agent_artifacts", "artifact_edit", "document_delivery_service"):
                mocks.enter_context(patch(f"app.services.{module}.settings", replace(settings, upload_dir=root)))
            await self.context(persistence, FixedPlanner([call]), query="生成可下载 TXT 文件，不联网。")
            self.assertTrue(self.call("finish", claim, status="succeeded", content="已生成附件"))
            chat = db.get(ChatRun, rid)
            self.assertEqual(message_ids(db, "u", "c"), [chat.assistant_message_id])
            self.assertEqual(message_ids(db, "v", "c"), [])
            self.assertEqual(deliveries(db, "v", run_id=rid), [])
            artifact, = AgentArtifactStore(db).for_run(chat, kind="rendered_file")
            source_path = Path(root) / json.loads(artifact.content_json)["storage_key"]
            data = source_path.read_bytes()
            self.assertEqual(data, "交付正文\n".encode())
            item = db.get(ProjectFile, "f")
            item.storage_key = "u/notes.txt"
            original = item.parsed_text.encode()
            before = Path(root) / item.storage_key
            before.write_bytes(original)
            db.commit()
            service = AgentRuntimeService(db)
            def status(approval_id):
                result, = deliveries(db, "u", assistant_message_id=chat.assistant_message_id)
                self.assertEqual([result], deliveries(db, "u", run_id=rid))
                return next(x["status"] for x in result["deliveries"] if x["approval_id"] == approval_id)
            def propose():
                return prepare_replace(db, "u", artifact.id, "f", baseline)
            def apply(proposal):
                token = service.issue_approval_challenge(user_id="u", approval_id=proposal.approval_id)
                return service.apply_approved_file_edit(user_id="u", approval_id=proposal.approval_id, approval_token=token)
            delivery = ArtifactDeliveryService(db)
            create = delivery.prepare("u", artifact.id)["approval_id"]
            token = service.issue_approval_challenge(user_id="u", approval_id=create)
            self.assertTrue(delivery.decide("u", create, token=token)["revision_id"])
            self.assertEqual(status(create), "verified")
            baseline = prepare_replace(db, "u", artifact.id, "f")["revision_id"]
            rejected = propose()
            self.assertEqual(status(rejected.approval_id), "pending")
            service.reject_approval(user_id="u", approval_id=rejected.approval_id)
            self.assertEqual(status(rejected.approval_id), "rejected")
            self.assertEqual(before.read_bytes(), original)
            conflict = propose()
            item.parsed_text = "并发更新"
            db.commit()
            with self.assertRaises(AgentRuntimeError):
                apply(conflict)
            self.assertEqual(status(conflict.approval_id), "conflict")
            with self.assertRaises(ArtifactDeliveryError):
                prepare_replace(db, "u", artifact.id, "f")
            db.rollback()
            before.write_bytes(item.parsed_text.encode())
            baseline = prepare_replace(db, "u", artifact.id, "f")["revision_id"]
            proposal = propose()
            self.assertEqual(proposal.approval_id, propose().approval_id)
            with self.assertRaises(AgentRuntimeError):
                service.apply_trusted_workspace_file_edit(user_id="u", proposal=proposal)
            db.rollback()
            for path in [source_path, before]:
                good = path.read_bytes()
                path.write_bytes(b"changed")
                with self.assertRaises(AgentRuntimeError):
                    apply(proposal)
                db.rollback()
                path.write_bytes(good)
            denied = WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False)
            db.add(denied)
            db.commit()
            with self.assertRaises(AgentRuntimeError):
                apply(proposal)
            db.rollback()
            db.delete(denied)
            db.commit()
            applied = apply(proposal)
            self.assertEqual(status(proposal.approval_id), "verified")
            self.assertEqual(db.get(FileRevision, applied.revision_id).source_step_id, proposal.step_id)
            again = service.apply_approved_file_edit(user_id="u", approval_id=proposal.approval_id, approval_token="")
            self.assertEqual(again.revision_id, applied.revision_id)
            path = Path(root) / item.storage_key
            self.assertEqual(path.read_bytes(), data)
            path.write_bytes(b"changed")
            self.assertEqual(status(proposal.approval_id), "unverified")
            path.write_bytes(data)
            approval = db.get(AgentApproval, proposal.approval_id)
            approval.result_json = "{}"
            db.commit()
            self.assertEqual(status(proposal.approval_id), "unverified")
            apply(service.propose_file_restore(user_id="u", file_id="f", revision_id=baseline))
            self.assertEqual((Path(root) / item.storage_key).read_text(), "并发更新")
