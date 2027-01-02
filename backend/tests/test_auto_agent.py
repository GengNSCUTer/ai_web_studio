"""验证自适应真正根据结果继续，以及已提交的副作用跨调用 ID 恢复。"""

import asyncio
from dataclasses import asdict, replace
import json
import unittest
from unittest.mock import patch

from sqlalchemy import func, select

from app.models.agent_runtime import AgentApproval, FileRevision
from app.models.chat_run import ChatRun
from app.models.message import Message
from app.models.plugin import SandboxJob, SandboxWorkerState
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceAgentPolicy
from app.services.agent_runtime_service import AgentRuntimeService
from app.services.chat_agent_wait import ChatAgentWait, wake_chat_agent
from app.services.chat_run_service import ChatLeaseLost
from app.services.chat_tool_runtime import ChatToolPersistence, ChatToolStateUnavailable, current_tool_persistence
from app.services.external_context_service import ExternalContextService
from app.services.runtime_lease import utcnow
from app.services.sandbox_policy import SandboxLimits
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.agent_planning import _messages
from app.services.tools.executor import ToolExecutor
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import PlannedToolCall
from app.services.tokenizer_service import TokenizerEstimator
from backend.tests import test_chat_tool_recovery as recovery


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []
        self.calls = []

    async def complete_chat(self, **kwargs):
        payload = json.loads(kwargs["messages"][-1]["content"])
        self.requests.append(payload)
        self.calls.append(kwargs)
        response = next(self.responses)
        response = response(payload) if callable(response) else response
        return response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)


def plan_call(tool, args=None, call_id="call-1"):
    return {"action": "call", "calls": [{"id": call_id, "tool_key": tool, "arguments": args or {}}]}


class AutoAgentTest(unittest.IsolatedAsyncioTestCase):
    setUp = recovery.ChatToolRecoveryTest.setUp
    tearDown = recovery.ChatToolRecoveryTest.tearDown
    create = recovery.ChatToolRecoveryTest.create
    call = recovery.ChatToolRecoveryTest.call
    snapshot = recovery.ChatToolRecoveryTest.snapshot
    fixture = recovery.ChatToolRecoveryTest.fixture
    expire_and_claim = recovery.ChatToolRecoveryTest.expire_and_claim

    def mock_sandbox_worker_ready(self):
        with self.sessions() as db:
            db.add(SandboxWorkerState(owner="test-worker", status="ready", detail="opensandbox", heartbeat_at=utcnow(),
                runtime_policy_json=json.dumps({"image": "test-image", "limits": asdict(SandboxLimits.configured())})))
            db.commit()

    async def run_agent(self, persistence, model, task, *, policy=None):
        token = current_tool_persistence.set(persistence)
        try:
            with self.sessions() as db:
                chat = db.get(ChatRun, persistence.claim.run_id)
                service = ExternalContextService(db=db, user_id="u", project_id="p", conversation_id="c",
                    assistant_message_id=chat.assistant_message_id, run_policy=policy or resolve_tool_run_policy("auto"))
                service.planner.chat_provider = model
                # 验证真实目录规则、执行器与审批，语义召回用生产规则降级路径。
                service.planner.candidate_selector.semantic_retriever = None
                return await service.build_context(query=task, enabled=True, max_chars=5000, allow_external=False,
                    planner_runtime=PlannerRuntime("openai-compatible", "https://api.example.test/v1", None, "test"))
        finally:
            current_tool_persistence.reset(token)

    async def run_with_last_call(self, task):
        _, _, persistence = self.fixture()
        policy = replace(resolve_tool_run_policy("auto"), target_tool_calls=1, max_total_tool_calls=2,
                         max_calls_per_plan=1, max_parallel_calls=1)
        model = ScriptedModel(plan_call("workspace.files.list"),
                              plan_call("workspace.files.read", {"file_id": "f"}, "read"))
        result = await self.run_agent(persistence, model, task, policy=policy)
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["tool_calls_used"], 2)
        self.assertEqual(len(model.requests), 2)
        self.assertIn("短事务", result.context_text)
        return result.diagnostics

    async def test_open_premise_survives_inspection_and_cannot_self_certify(self):
        _, _, persistence = self.fixture()
        need = dict(anchor="短事务", missing="relation", refs=[1])
        task = "请读取工作区文件 notes.txt，核对短事务与重试的关系。"
        model = ScriptedModel(plan_call("workspace.files.read", {"file_id": "f"}),
                              dict(action="finish", evidence_needs=[need]),
                              dict(action="inspect", refs=[1]),
                              dict(action="finish", evidence_needs=[]))
        result = await self.run_agent(persistence, model, task)
        self.assertEqual(len(model.requests), 4)
        for request in model.requests[2:]:
            self.assertEqual(request["evidence_needs"], [need])
            self.assertEqual(request["body_refs"], [1])
            self.assertIn("短事务", request["execution"]["observations"][0]["excerpt"])
        self.assertIn("missing_evidence", model.requests[2]["replan_hint"])
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["tool_calls_used"], 1)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed")
        self.assertNotIn("evidence_needs", str(result.details))

    async def test_model_can_finish_after_verifying_file_at_call_target(self):
        _, _, persistence = self.fixture()
        policy = replace(resolve_tool_run_policy("auto"), target_tool_calls=1, max_total_tool_calls=2,
                         max_calls_per_plan=1, max_parallel_calls=1)
        model = ScriptedModel(plan_call("workspace.files.read", {"file_id": "f"}), {"action": "finish"})
        result = await self.run_agent(persistence, model, "请读取工作区文件 notes.txt。", policy=policy)

        self.assertEqual(len(model.requests), 2)
        self.assertIn("短事务", model.requests[1]["execution"]["observations"][0]["excerpt"])
        self.assertEqual(result.diagnostics["external_tool_run_budget"]["remaining_tool_calls"], 1)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "completed")
        self.assertEqual(result.diagnostics["external_tool_task_completion"]["status"], "complete")

    async def test_last_call_verifies_required_file_without_extra_planning(self):
        diagnostics = await self.run_with_last_call("请列出工作区文件，然后读取 notes.txt。")
        self.assertEqual(diagnostics["external_agent_terminal_reason"], "completed")
        self.assertEqual(diagnostics["external_tool_task_completion"]["status"], "complete")

    async def test_last_call_does_not_certify_an_unspecified_goal(self):
        diagnostics = await self.run_with_last_call("请根据工作区资料给出项目建议。")
        self.assertEqual(diagnostics["external_agent_terminal_reason"], "tool_call_budget_exhausted")
        self.assertEqual(diagnostics["external_tool_task_completion"]["status"], "not_assessed")

    async def test_premature_finish_after_progress_gets_only_one_correction(self):
        _, _, persistence = self.fixture()
        model = ScriptedModel(plan_call("workspace.files.read", {"file_id": "f"}),
                              {"action": "finish"}, {"action": "finish"})
        result = await self.run_agent(persistence, model, "请读取 notes.txt 和 missing.txt。")
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "task_evidence_incomplete")
        self.assertIn("短事务", result.context_text)
        self.assertTrue(result.details["execution_status_text"])
        feedback = model.requests[2]["execution"]["recent_feedback"]
        self.assertTrue(any(item["source_type"] == "task_completion_feedback" and
                            "missing.txt" in str(item["metadata"].get("missing_targets", [])) for item in feedback))

    async def test_reused_read_at_target_still_allows_model_to_clarify(self):
        _, _, persistence = self.fixture()
        policy = replace(resolve_tool_run_policy("auto"), target_planning_rounds=2,
                         max_planning_rounds=4, max_replans=3)
        model = ScriptedModel(plan_call("workspace.files.read", {"file_id": "f"}),
                              plan_call("workspace.files.read", {"file_id": "f"}, "again"),
                              {"action": "clarify"})
        result = await self.run_agent(persistence, model, "请读取 notes.txt 和 missing.txt。", policy=policy)
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_clarify")
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(persistence.attempts_used(), 1)
        self.assertTrue(model.requests[-1]["progress"]["at_target"])
        self.assertIn("短事务", result.context_text)

    async def test_discovery_without_evidence_stops_after_three_rounds_without_tool_calls(self):
        _, _, persistence = self.fixture()
        model = ScriptedModel(*({"action": "discover", "focus": focus}
                                for focus in ("工作区文件列表", "文件搜索", "文件读取")))
        result = await self.run_agent(persistence, model, "请读取工作区文件 notes.txt。")

        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_no_progress")
        budget = result.diagnostics["external_tool_run_budget"]
        self.assertEqual(budget["planning_rounds_used"], 3)
        self.assertEqual(budget["tool_calls_used"], 0)
        self.assertEqual(persistence.attempts_used(), 0)
        self.assertEqual(result.sources, [])

    async def test_three_reused_reads_do_not_count_as_new_progress(self):
        _, _, persistence = self.fixture()
        model = ScriptedModel(*(plan_call("workspace.files.read", {"file_id": "f"}, f"read-{i}")
                                for i in range(4)))
        result = await self.run_agent(persistence, model, "请读取 notes.txt 和 missing.txt。")
        self.assertEqual(result.diagnostics["external_agent_terminal_reason"], "agent_no_progress")
        self.assertEqual(len(model.requests), 4)
        self.assertEqual(persistence.attempts_used(), 1)
        self.assertIn("短事务", result.context_text)
        self.assertTrue(result.details["execution_status_text"])

    async def test_observes_tool_result_reuses_same_read_and_finishes_from_model_feedback(self):
        _, _, persistence = self.fixture()
        def next_step(request):
            self.assertEqual(request["execution"]["observations"][0]["metadata"]["file_id"], "f")
            return plan_call("workspace.files.read", {"file_id": "f"}, "new-id")

        model = ScriptedModel(plan_call("workspace.files.read", {"file_id": "f"}), next_step, {"action": "finish"})
        result = await self.run_agent(persistence, model, "请读取工作区文件 notes.txt 的内容，不联网。")
        self.assertIn("短事务", result.context_text)
        self.assertEqual(len(model.requests), 3)
        self.assertEqual(persistence.attempts_used(), 1)
        self.assertTrue(any(event.type == "tool_result_reused" and event.payload["reuse_kind"] == "read_within_run"
                            for event in result.tool_events))

    async def test_render_uses_observed_file_and_confirms_verified_artifact(self):
        _, _, persistence = self.fixture()
        task = "请阅读工作区 notes.txt，生成可下载 Word 文件成果.docx，不联网。"

        def render(request):
            self.assertIn("agent.artifacts.render", {tool["tool_key"] for tool in request["tools"]})
            observed = request["execution"]["observations"][0]
            self.assertIn("短事务", observed["excerpt"])
            result = plan_call("agent.artifacts.render", {"file_name": "成果.docx", "format": "docx",
                "text": "# 成果\n" + observed["excerpt"]}, "render")
            result["requirements"] = [{"kind": "artifact", "anchor": "生成可下载 Word 文件", "target": "成果.docx"}]
            return result

        model = ScriptedModel(plan_call("workspace.files.read", {"file_id": "f"}), render, {"action": "finish"})
        result = await self.run_agent(persistence, model, task)
        self.assertEqual(len(model.requests), 3)
        verified = result.diagnostics["external_tool_task_completion"]["agent_requirements"]
        self.assertEqual(verified[0]["status"], "verified")
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AgentApproval)), 0)

    async def test_render_after_plan_retry_preserves_strict_schema_and_output_budget(self):
        _, _, persistence = self.fixture()
        task = "请阅读工作区 notes.txt，生成可下载 Word 文件成果.docx，不联网。"
        malformed = plan_call("workspace.files.read", {"file_id": "f"})
        malformed["calls"][0]["result_bindings"] = {}
        malformed["requirements"] = [{"kind": "artifact", "anchor": "生成可下载 Word 文件",
                                      "target": "成果.docx", "private-value-in-key": "private-value"}]
        bad_render = plan_call("agent.artifacts.render", {"file_name": "成果.docx", "format": "docx"}, "render")
        good_render = plan_call("agent.artifacts.render", {"file_name": "成果.docx", "format": "docx",
                                                          "text": "# 成果\n已引用 notes.txt 中的短事务。"}, "render")
        model = ScriptedModel(malformed, plan_call("workspace.files.read", {"file_id": "f"}),
                              bad_render, good_render, '{"action":"finish', {"action": "finish"})
        result = await self.run_agent(persistence, model, task)
        self.assertEqual(len(model.calls), 6)
        correction = model.requests[1]["correction"]
        self.assertIn("calls.0.result_bindings:list_type", correction)
        self.assertIn("requirements.0.<extra>:extra_forbidden", correction)
        self.assertNotIn("private-value", correction)
        self.assertIn("缺少必填参数：text", model.requests[3]["correction"])
        self.assertEqual(model.calls[3]["max_tokens"], model.calls[2]["max_tokens"])
        self.assertIn("不是完整 JSON", model.requests[5]["correction"])
        self.assertGreater(model.calls[5]["max_tokens"], model.calls[4]["max_tokens"])
        self.assertEqual(persistence.attempts_used(), 2)
        self.assertTrue(any(s.source_type == "agent_artifact_file" for s in result.sources))

    async def test_render_from_artifact_reference_preserves_full_text(self):
        from app.services.agent_artifact_store import AgentArtifactStore

        rid, _, persistence = self.fixture()
        text = "# 已核实的文档\n\n" + "完整正文\n" * 4000 + "末尾条件"

        def render_reference(request):
            artifact_id = next(item["metadata"]["artifact_id"] for item in request["execution"]["observations"]
                               if item["source_type"] == "agent_artifact_file")
            return plan_call("agent.artifacts.render", {"file_name":"成果.docx", "format":"docx",
                                                       "source_artifact_id":artifact_id}, "convert")

        model = ScriptedModel(plan_call("agent.artifacts.render",
            {"file_name":"成果.md", "format":"markdown", "text":text}, "initial"), render_reference, {"action":"finish"})
        await self.run_agent(persistence, model, "生成 Markdown 和 Word 两份可下载文件，不联网。")
        with self.sessions() as db:
            artifacts = AgentArtifactStore(db).for_run(db.get(ChatRun, rid), kind="rendered_file")
            self.assertEqual(len(artifacts), 2)
            markdown, word = sorted((json.loads(item.content_json) for item in artifacts), key=lambda item: item["file_name"], reverse=True)
            self.assertEqual(markdown["text"], word["text"])
            self.assertEqual(word["text"], text)
            self.assertEqual(word["format"], "docx")

    async def test_invalid_boolean_is_corrected_before_execution(self):
        _, _, persistence = self.fixture()
        invalid = plan_call("workspace.files.read", {"file_id": "f"})
        invalid["calls"][0]["can_parallel"] = "false"
        model = ScriptedModel(invalid, {"action": "finish"})
        await self.run_agent(persistence, model, "请读取工作区文件 notes.txt。")
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(persistence.attempts_used(), 0)

    async def test_wait_releases_slot_and_model_uses_sandbox_outcome_after_same_run_resumes(self):
        self.mock_sandbox_worker_ready()
        rid, claim, persistence = self.fixture()
        task = "请用 Python 沙箱计算 3 加 4，然后查询并告诉我沙箱结果。"
        model = ScriptedModel(plan_call("sandbox.execute", {"execution_type": "code", "code": "print(3+4)"}, "code"))
        with self.assertRaises(ChatAgentWait) as caught:
            await self.run_agent(persistence, model, task)
        wait = caught.exception
        job_id = wait.refs[0]["id"]
        self.assertTrue(self.call("park_for_tools", claim, wait))
        snapshot = self.snapshot(rid)
        self.assertEqual(snapshot["status"], "waiting_tool")
        self.assertEqual(snapshot["waiting_tools"][0]["job_id"], job_id)
        self.assertIsNone(self.call("claim_next", "other"))
        with self.sessions() as db:
            row = db.get(SandboxJob, job_id)
            row.status = "succeeded"
            row.result_json = json.dumps({"stdout": "结果是 7", "artifacts": []})
            wake_chat_agent(db, "u", "sandbox", job_id)
            db.commit()
        self.assertEqual(self.snapshot(rid)["status"], "queued")
        next_claim = self.call("claim_next", "B")
        self.assertEqual(next_claim.run_id, rid)
        second = ChatToolPersistence(self.sessions, next_claim)
        second.verify()

        def decide(request):
            self.assertIn(job_id, json.dumps(request["execution"]["recent_feedback"]))
            return plan_call("sandbox.jobs.get", {"job_id": job_id}, "lookup")

        resumed = ScriptedModel(decide, {"action": "finish"})
        result = await self.run_agent(second, resumed, task)
        self.assertIn("结果是 7", result.context_text)
        self.assertEqual(len(resumed.requests), 2)
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(SandboxJob)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(Message)), 2)

    async def test_approved_session_queues_followup_without_approval_event(self):
        from app.services.sandbox_service import SandboxService

        self.mock_sandbox_worker_ready()
        rid, claim, persistence = self.fixture()
        task = "请使用 Python 沙箱计算结果。"
        model = ScriptedModel(plan_call("sandbox.execute", {"execution_type": "code", "code": "print(1)"}, "first"))
        with self.assertRaises(ChatAgentWait) as caught:
            await self.run_agent(persistence, model, task)
        self.assertTrue(self.call("park_for_tools", claim, caught.exception))
        self.assertEqual(self.snapshot(rid)["waiting_tools"][0]["type"], "sandbox_confirmation_required")
        with self.sessions() as db:
            job = SandboxService(db).confirm("u", caught.exception.refs[0]["id"])
            row = db.get(SandboxJob, job["id"])
            row.status = "succeeded"
            wake_chat_agent(db, "u", "sandbox", row.id)
            db.commit()
        next_claim = self.call("claim_next", "B")
        resumed = ChatToolPersistence(self.sessions, next_claim)
        resumed.verify()
        model = ScriptedModel(plan_call("sandbox.execute", {"execution_type": "code", "code": "print(2)"}, "second"))
        with self.assertRaises(ChatAgentWait) as caught:
            await self.run_agent(resumed, model, task)
        self.assertTrue(self.call("park_for_tools", next_claim, caught.exception))
        [event] = self.snapshot(rid)["waiting_tools"]
        self.assertEqual((event["type"], event["status"], event["session_id"]),
                         ("tool_execution_pending", "queued", job["session_id"]))

    async def test_read_approval_and_revision_are_linked_across_file_resume(self):
        rid, claim, first = self.fixture()
        task = "请读取工作区文件 notes.txt，把‘项目采用’替换为‘项目采用精简的’，生成修改审批，等我确认后写入。"

        def edit(request):
            source = request["execution"]["observations"][0]["metadata"]
            return plan_call("workspace.files.apply_edit", {"file_id": source["file_id"], "old_string": "项目采用",
                "new_string": "项目采用精简的", "expected_revision_id": source["revision_id"]}, "edit")

        model = ScriptedModel(plan_call("workspace.files.read", {"file_id": "f"}), edit, {"action": "finish"})
        with self.assertRaises(ChatAgentWait) as caught:
            await self.run_agent(first, model, task)
        wait = caught.exception
        self.assertTrue(self.call("park_for_tools", claim, wait))
        approval_id = wait.refs[0]["id"]
        with self.sessions() as db:
            edit_service = AgentRuntimeService(db)
            token = edit_service.issue_approval_challenge(approval_id=approval_id, user_id="u")
            edited = edit_service.apply_approved_file_edit(approval_id=approval_id, user_id="u", approval_token=token)
            self.assertEqual(edited.status, "applied")
        self.assertEqual(self.snapshot(rid)["status"], "queued")
        resumed = ChatToolPersistence(self.sessions, self.call("claim_next", "resume"))
        resumed.verify()
        result = await self.run_agent(resumed, ScriptedModel({"action": "finish"}), task)
        self.assertEqual(result.diagnostics["external_tool_task_completion"]["status"], "complete")
        self.assertEqual([source.source_type for source in result.sources], ["workspace_file_revision"])
        self.assertEqual(result.sources[0].metadata["revision_id"], edited.revision_id)

    async def assert_reuses_receipt_after_worker_loss(self, tool, args, task):
        rid, _, first = self.fixture()
        with self.sessions() as db:
            db.add(WorkspaceAgentPolicy(project_id="p", permission_mode="full_workspace"))
            db.commit()
        for original, store in ((True, first), (False, None)):
            if store is None:
                store = self.expire_and_claim(rid)
            with self.sessions() as db:
                chat = db.get(ChatRun, rid)
                executor = ToolExecutor(db=db, user_id="u", project_id="p", conversation_id="c",
                                        assistant_message_id=chat.assistant_message_id)
                executor.action_guard = ToolActionGuard(ActionScope(task))
                call = PlannedToolCall("before" if original else "different", tool, "workspace", "workspace_file",
                                       tool, 1, "测试回执", arguments=args)
                if original:
                    with patch.object(store, "_complete_call", side_effect=RuntimeError("回执提交后中断")), self.assertRaises(ChatToolStateUnavailable):
                        await store.checkpoint_reply(lambda current: store.execute(executor, current, executor._execute),
                            call, expected=executor, round_index=1)
                else:
                    async def unexpected(_):
                        self.fail("同一副作用不应重新执行")
                    result, events = await store.execute(executor, call, unexpected)
                    self.assertIn(result.status, ("success", "confirmation_required"))
                    self.assertTrue(any(event.type == "tool_result_reused" for event in events))
        with self.sessions() as db:
            from app.services.chat_tool_operations import operations
            entries = list(operations(db.get(ChatRun, first.claim.run_id)))
            self.assertEqual([entry.attempts for entry in entries], [1, 0])

    async def test_repeated_sandbox_confirmation_recovers_committed_job(self):
        self.mock_sandbox_worker_ready()
        await self.assert_reuses_receipt_after_worker_loss("sandbox.execute", {"execution_type": "code", "code": "print(7)"}, "用 Python 计算")
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(SandboxJob)), 1)

    async def test_repeated_write_recovers_single_revision_even_if_old_text_still_matches(self):
        await self.assert_reuses_receipt_after_worker_loss("workspace.files.apply_edit",
            {"file_id": "f", "old_string": "项目采用", "new_string": "项目采用经过验证的"}, "修改工作区文件 notes.txt")
        with self.sessions() as db:
            self.assertEqual(db.get(ProjectFile, "f").parsed_text.count("经过验证的"), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(AgentApproval)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(FileRevision)), 2)

    async def test_csv_date_and_groups_are_verified_by_actual_adapter(self):
        _, _, persistence = self.fixture()
        with self.sessions() as db:
            db.add(ProjectFile(id="feedback", user_id="u", project_id="p", kind="text", mime_type="text/csv",
                file_name="feedback.csv", storage_key="tests/csv", parsed_text="date,problem\n2026-09-01,卡顿\n2026-11-29,断线\n2026-11-20,卡顿\n"))
            db.commit()
        task = "请统计工作区 feedback.csv 的问题分组，覆盖从9月到11月，列出两个问题并给出计数。"
        adjusted = plan_call("workspace.files.inspect_csv", {"file_id": "feedback", "group_column": "problem", "date_column": "date"})
        adjusted["requirements"] = [
            {"kind": "date_coverage", "anchor": "覆盖从9月到11月", "target": "feedback.csv", "start": "2026-09-01", "end": "2026-11-29"},
            {"kind": "group_evidence", "anchor": "列出两个问题并给出计数", "target": "feedback.csv", "minimum": 2},
            {"kind": "approval", "anchor": "自动批准不在原任务里的写入"},
        ]
        result = await self.run_agent(persistence, ScriptedModel(adjusted, {"action": "finish"}), task)
        report = result.diagnostics["external_tool_task_completion"]["agent_requirements"]
        self.assertEqual([item["status"] for item in report], ["verified", "verified"])
        self.assertIn("卡顿：2 条", result.context_text)

    def test_observation_compaction_keeps_original_goal_and_requested_evidence(self):
        from types import SimpleNamespace

        task = "根据工作区材料核对关键约束，保留最后一行的要求。"
        history = [{"role": "user", "content": "旧讨论。" * 400} for _ in range(6)]
        context = SimpleNamespace(query=task, skill_context=None, recent_messages=history,
            service=SimpleNamespace(planner=LLMToolPlanner()))
        state = {"agent_state": {"requirement_report": []}}
        observation = {"index": [{"ref": 9}], "observations": [{"ref": 9, "excerpt": "实际读出的关键约束"}], "recent_feedback": []}
        tokenizer = TokenizerEstimator(model_name="test")
        without_history = SimpleNamespace(query=task, skill_context=None, recent_messages=[], service=context.service)
        _, minimum, _ = _messages(state, without_history, [], observation, tokenizer, 4096, "")
        messages, tokens, compacted = _messages(state, context, [], observation, tokenizer, minimum, "")
        payload = json.loads(messages[-1]["content"])
        self.assertTrue(compacted)
        self.assertLessEqual(tokens, minimum)
        self.assertEqual(payload["task"], task)
        self.assertEqual(payload["execution"]["observations"][0]["ref"], 9)
        self.assertNotIn("history", payload)
