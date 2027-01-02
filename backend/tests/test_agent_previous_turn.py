"""普通聊天补参通过真实 Worker、规划器、工具图和本地文件读取。"""

import json
import os
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import Text, column, create_engine, select, table, text
from sqlalchemy.orm import Session

from app.core.database import engine
from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.message import Message
from app.models.user import User
from app.repositories.previous_chat_turn import PreviousChatTurn
from app.schemas.message import ChatStreamRequest
from app.services.chat_provider_service import ChatStreamEvent
from app.services.chat_run_service import ChatRunService
from app.services.chat_run_worker import ChatRunWorker
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.previous_turn import _field, pending_reads
from app.services.tools.schemas import ToolExecutionFeedbackError
from backend.tests.test_auto_agent import plan_call
from scripts.auto_tasks import Task, seed
from scripts.followup_experiment import OWNER, isolated_workspace


class OfflineProvider:
    fixture_settings = dict(provider_type="openai-compatible", default_model="offline",
                            api_base_url="https://fixture.invalid", api_key="synthetic", max_tokens=1024)

    async def complete_chat(self, **kwargs):
        item = json.loads(kwargs["messages"][-1]["content"])
        if "tools" not in item:
            raise AssertionError("unexpected non-planner request")
        self.requests.append(item)
        decision = next(self.plan, {"action": "finish"})
        return json.dumps(decision(item) if callable(decision) else decision)

    async def stream_chat_events(self, **kwargs):
        yield ChatStreamEvent("answer_delta", self.reply)
        yield ChatStreamEvent("provider_finish", data={"finish_reason": "stop"})


class PreviousTurnTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = OfflineProvider()
        self.sessions = self.enterContext(isolated_workspace(self.provider))
        self.enterContext(patch.object(engine, "connect", side_effect=AssertionError("只允许隔离工作区")))
        self.enterContext(patch("app.services.tools.planner.ChatProviderService", return_value=self.provider))
        self.enterContext(patch("app.services.external_context_service.ToolSemanticRetriever", return_value=None))
        self.worker = ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: self.provider)

    async def chat(self, query, *plan, reply, first=False):
        with self.sessions() as db:
            if first:
                task = Task("synthetic", query, (("x", "核对专用标记 QZ913。"),), "done")
                rid = seed(db, task, "offline")
            else:
                payload = ChatStreamRequest(conversation_id="chat", content=query, tool_run_mode="auto")
                rid = ChatRunService(db).create(user=db.get(User, OWNER), payload=payload).id
        self.provider.plan, self.provider.reply, self.provider.requests = iter(plan), reply, []
        await self.worker.run_once()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual(run.status, "succeeded", run.error_code)
            self.assertEqual(db.get(Message, run.assistant_message_id).content, reply)
        return run, self.provider.requests

    async def test_download_receipt_is_history_not_a_new_grant(self):
        import tempfile
        from app.core.config import settings
        from app.models.agent_runtime import AgentApproval
        from app.models.project_file import ProjectFile
        from app.services.chat_tool_operations import operations

        key = "agent.artifacts.render"
        call = plan_call(key, dict(format="text", file_name="简报.txt", text="只交给本人。"))
        with tempfile.TemporaryDirectory() as path, patch.dict(vars(settings), upload_dir=path):
            first, prompts = await self.chat("给我一份 txt 下载版，不要保存到工作区。", call, dict(action="finish"),
                                             first=True, reply="已交付。")
            self.assertIn("returned_writes", prompts[-1]["execution"])
            self.assertEqual(len([x for x in operations(first) if x.business_receipt]), 1)
            _, prompts = await self.chat("上一份下载文件是什么格式？", dict(action="finish"), reply="纯文本。")
            self.assertEqual(prompts[0]["previous_effects"]["receipts"], {key: {"created": 1}})
            self.assertFalse(prompts[0]["execution"]["observations"])
            self.assertNotIn("returned_writes", prompts[0]["execution"])
            _, prompts = await self.chat("改主意了，只预览，不导出。", dict(action="finish"), reply="只展示内容。")
            self.assertNotIn(key, str(prompts[0]["tools"] + prompts[0].get("catalog", [])))
            self.assertNotIn("previous_effects", prompts[0])
            with self.sessions() as db:
                self.assertIsNone(db.scalar(select(AgentApproval)))
                self.assertEqual(db.get(ProjectFile, "x").parsed_text, "核对专用标记 QZ913。")

    async def edit_turn(self, query, *, first=False, conversation="chat"):
        from app.models.agent_runtime import AgentApproval

        def submit(item):
            facts = item["execution"]["observations"][0]["metadata"]
            return plan_call("workspace.files.apply_edit", dict(file_id="x", old_string="QZ913", new_string="状态正常",
                              expected_revision_id=facts["revision_id"]), "edit")

        with self.sessions() as db:
            if first:
                rid = seed(db, Task("synthetic", query, (("x", "内部标记 QZ913。"),), "done"), "offline")
            else:
                payload = ChatStreamRequest(conversation_id=conversation, content=query, tool_run_mode="auto")
                rid = ChatRunService(db).create(user=db.get(User, OWNER), payload=payload).id
        self.provider.plan = iter([plan_call("workspace.files.read", dict(file_id="x")), submit, dict(action="finish")])
        self.provider.requests, self.provider.reply = [], "已核对。"
        await self.worker.run_once()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual(run.status, "waiting_tool", run.error_code)
            return run, db.scalars(select(AgentApproval).filter_by(status="pending")).one()

    async def test_rejected_edit_requires_a_new_confirmation_even_with_full_access(self):
        from app.models.agent_runtime import AgentApproval, FileRevision
        from app.models.project_file import ProjectFile
        from app.models.tool_config import WorkspaceAgentPolicy
        from app.services.agent_runtime_service import AgentRuntimeService, AgentRuntimeError

        query = "请读取 x.md，将 QZ913 替换为状态正常。"
        first, old = await self.edit_turn(query, first=True)
        with self.sessions() as db:
            service = AgentRuntimeService(db)
            token = service.issue_approval_challenge(user_id=OWNER, approval_id=old.id)
            service.reject_approval(user_id=OWNER, approval_id=old.id)
            db.add(WorkspaceAgentPolicy(project_id="project", permission_mode="full_workspace"))
            db.commit()
        await self.worker.run_once()
        second, fresh = await self.edit_turn(query)
        self.assertNotEqual(first.assistant_message_id, second.assistant_message_id)
        self.assertNotEqual(old.id, fresh.id)
        effects = self.provider.requests[0]["previous_effects"]["receipts"]
        self.assertEqual(effects, {"workspace.files.apply_edit": {"rejected": 1}})
        with self.sessions() as db:
            service = AgentRuntimeService(db)
            self.assertEqual(db.get(AgentApproval, old.id).status, "rejected")
            self.assertEqual(db.get(ProjectFile, "x").parsed_text, "内部标记 QZ913。")
            with self.assertRaises(AgentRuntimeError):
                service.apply_approved_file_edit(user_id=OWNER, approval_id=fresh.id, approval_token=token)
            new_token = service.issue_approval_challenge(user_id=OWNER, approval_id=fresh.id)
            applied = service.apply_approved_file_edit(user_id=OWNER, approval_id=fresh.id, approval_token=new_token)
            again = service.apply_approved_file_edit(user_id=OWNER, approval_id=fresh.id, approval_token=new_token)
            self.assertEqual(again.revision_id, applied.revision_id)
            self.assertEqual(len(list(db.scalars(select(FileRevision)))), 2)
            self.assertEqual(db.get(ProjectFile, "x").parsed_text, "内部标记 状态正常。")
        await self.worker.run_once()
        _, prompts = await self.chat("再次读取 x.md，如果还没修改才申请修改。", dict(action="finish"), reply="已处理。")
        self.assertEqual(prompts[0]["previous_effects"]["receipts"], {"workspace.files.apply_edit": {"applied": 1}})

    async def test_fresh_conversation_can_request_again_but_not_inherit_approval(self):
        from app.models.agent_runtime import AgentApproval, PatchDraft
        from app.models.conversation import Conversation
        from app.models.project_file import ProjectFile
        from app.services.agent_runtime_service import AgentRuntimeService, AgentRuntimeError

        query = "请读取 x.md，将 QZ913 替换为状态正常。"
        first, old = await self.edit_turn(query, first=True)
        with self.sessions() as db:
            AgentRuntimeService(db).reject_approval(user_id=OWNER, approval_id=old.id)
            db.add(Conversation(id="other", project_id="project", user_id=OWNER, model_name="offline"))
            db.commit()
        await self.worker.run_once()
        second, fresh = await self.edit_turn(query, conversation="other")
        self.assertNotEqual(fresh.id, old.id)
        self.assertNotIn("previous_effects", self.provider.requests[0])
        with self.sessions() as db:
            draft = db.scalar(select(PatchDraft).where(PatchDraft.run_id == fresh.run_id))
            service = AgentRuntimeService(db)

            def replay():
                service.propose_file_edit(user_id=OWNER, project_id="project", conversation_id="chat",
                    assistant_message_id=first.assistant_message_id, call_id="replayed", file_id="x",
                    old_string=draft.old_string, new_string=draft.new_string,
                    expected_revision_id=draft.base_revision_id, expected_content_hash=draft.base_content_hash)

            # 旧请求既不能取得新审批，也不能在新审批关闭后另建第三份。
            with self.assertRaises(AgentRuntimeError):
                replay()
            service.reject_approval(user_id=OWNER, approval_id=fresh.id)
            with self.assertRaises(AgentRuntimeError):
                replay()
            self.assertEqual(len(list(db.scalars(select(AgentApproval)))), 2)
            self.assertEqual(db.get(ProjectFile, "x").parsed_text, "内部标记 QZ913。")

    async def test_changed_generation_invalidates_confirmation(self):
        from app.models.project_file import ProjectFile
        from app.services.agent_runtime_service import AgentRuntimeService, AgentRuntimeError

        run, approval = await self.edit_turn("请读取 x.md，将 QZ913 替换为状态正常。", first=True)
        with self.sessions() as db:
            service = AgentRuntimeService(db)
            token = service.issue_approval_challenge(user_id=OWNER, approval_id=approval.id)
            db.get(Message, run.assistant_message_id).generation_id = "new-generation"
            db.commit()
            with self.assertRaises(AgentRuntimeError) as caught:
                service.apply_approved_file_edit(user_id=OWNER, approval_id=approval.id, approval_token=token)
            self.assertEqual(caught.exception.code, "approval_scope_changed")
            self.assertEqual(db.get(ProjectFile, "x").parsed_text, "内部标记 QZ913。")

    async def test_worker_flash_thinking_uses_default_window_for_each_auto_decision(self):
        from app.models.user_setting import UserSetting
        from app.services.chat_provider_service import ChatProviderService
        from app.services.setting_service import SettingService

        with self.sessions() as db:
            account = db.scalar(select(UserSetting).filter_by(user_id=OWNER))
            account.model_context_window = SettingService.DEFAULT_OPENAI_CONTEXT_WINDOW
            account.max_tokens = None
            account.api_base_url = "https://api.deepseek.com/v1"
            account.default_model = "deepseek-flash"
            task = Task("synthetic", "请读取工作区文件 file_id=x。", (("x", "标记 QZ913。"),), "done")
            rid = seed(db, task, account.default_model, thinking=True)

        calls = []
        self.provider.reply = "标记 QZ913。[T1]"

        async def respond(_, request):
            params = json.loads(request.content)
            data = json.loads(params["messages"][-1]["content"])
            self.assertIn("tools", data)
            calls.append(params)
            reply = (plan_call("workspace.files.read", dict(file_id="x")) if len(calls) == 1
                     else dict(action="finish"))
            message = dict(content=json.dumps(reply), reasoning_content="private-thinking")
            return httpx.Response(200, json={"choices": [dict(index=0, finish_reason="stop", message=message)]})

        with patch("app.services.tools.planner.ChatProviderService", ChatProviderService), patch.object(
                httpx.AsyncHTTPTransport, "handle_async_request", respond):
            await self.worker.run_once()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            self.assertEqual(run.status, "succeeded", run.error_code)
            stats = json.loads(run.context_json)["stats"]
            self.assertEqual(int(stats["planner_thinking_enabled"]), 1)
            self.assertNotIn("private-thinking", run.context_json)
        self.assertEqual(len(calls), 2)
        for params in calls:
            self.assertEqual(params["thinking"], {"type": "enabled"})
            self.assertEqual(params["reasoning_effort"], "low")
            self.assertEqual(params["max_tokens"], 4096)
            self.assertNotIn("private-thinking", str(params))

    async def test_exact_request_after_capability_change_uses_newly_visible_reader_once(self):
        from app.services import agent_plugins

        reader = "workspace.files.read"
        query = "请列出工作区文件，并读取 file_id=x 的正文。"
        restrict = agent_plugins.restrict

        def hide_reader(stage, keys, *args, **kwargs):
            allowed = restrict(stage, keys, *args, **kwargs)
            return allowed - {reader} if stage == "candidates" else allowed

        with patch.object(agent_plugins, "restrict", hide_reader):
            _, first = await self.chat(query, dict(action="clarify"), first=True, reply="暂时不能读取。")
        self.assertNotIn(reader, {tool["tool_key"] for tool in first[0]["tools"]})
        _, requests = await self.chat(query, plan_call("workspace.files.list"),
                                      plan_call(reader, dict(file_id="x")), dict(action="finish"),
                                      reply="文件标记 QZ913。[T2]")
        self.assertIn(reader, requests[0]["previous_task"]["newly_disclosed"])
        self.assertIn("新增可用工具", requests[0]["next_step"])
        self.assertFalse(requests[0]["execution"]["observations"])
        self.assertTrue(all("previous_task" not in step for step in requests[1:]))
        self.assertIn("QZ913", json.dumps(requests[-1]["execution"]))

    async def test_short_reply_restores_read_schema_without_write_permission_or_old_evidence(self):
        clarify = dict(action="clarify")
        await self.chat("请读取工作区文件，并生成可下载的文件。", clarify, first=True,
                        reply="请补充文件标识和输出格式。")
        _, requests = await self.chat("Word。", clarify, reply="请授权生成文件，并补充文件标识。")
        prompt = requests[0]
        self.assertEqual(prompt["prior_turn"], dict(awaiting_input=True, steps=[]))
        self.assertIn("只问授权", prompt["next_step"])
        self.assertTrue(all(tool["read_only"] for tool in prompt["tools"]))
        self.assertNotIn("agent.artifacts.render", json.dumps(prompt["tools"] + prompt.get("catalog", [])))

        read = plan_call("workspace.files.read", dict(file_id="x"))
        with patch.object(ToolAdapterRunner, "run", side_effect=ToolExecutionFeedbackError("私有失败详情")):
            previous, changed = await self.chat("读取工作区文件 file_id=x。", read, clarify, reply="请确认正确标识。")
        self.assertNotIn("prior_turn", changed[0])
        current, requests = await self.chat("x。", read, reply="文件标记 QZ913。[T1]")
        prompt = requests[0]
        self.assertEqual([row["role"] for row in prompt["history"][-2:]], ["user", "assistant"])
        self.assertEqual(prompt["prior_turn"], dict(awaiting_input=True, steps=[
            dict(tool_key="workspace.files.read", execution_status="failed", retryable=False)], unfinished=[
            dict(tool_key="workspace.files.read", status="failed", count=1, failures={"tool_execution_failed": 1})]))
        self.assertIn("workspace.files.read", [tool["tool_key"] for tool in prompt["tools"]])
        self.assertFalse(prompt["execution"]["observations"])
        self.assertNotIn("私有失败详情", json.dumps(prompt, ensure_ascii=False))
        self.assertNotIn("QZ913", json.dumps(prompt))
        self.assertIn("QZ913", json.dumps(requests[1]["execution"]))
        self.assertNotIn("prior_turn", requests[1])
        self.check_scope(previous, current)

    async def test_exact_id_in_reply_is_verified_and_followed_by_current_page_only(self):
        field = dict(tool_key="workspace.files.read", argument="file_id")
        await self.chat("请读取工作区文件。", dict(action="clarify", clarification=field),
                        first=True, reply="请提供文件标识。")
        _, requests = await self.chat("x。", plan_call("workspace.files.read", {"file_id": "x"}),
                                      reply="文件标记 QZ913。[T1]")
        self.assertEqual(requests[0]["prior_turn"]["clarification"], field)
        self.assertEqual(requests[0]["file_reply"]["file_id"], "x")
        self.assertFalse(requests[0]["execution"]["observations"])
        self.assertNotIn("QZ913", json.dumps(requests[0]))
        self.assertNotIn("prior_turn", requests[1])
        self.assertEqual(requests[1]["file_reply"]["ref"], 1)
        self.assertNotIn("file_id", requests[1]["file_reply"])

    async def test_structured_reply_uses_current_rank_and_disclosed_field_only(self):
        field = {"tool_key": "workspace.files.read", "argument": "file_id"}
        clarify = dict(action="clarify", clarification=field)
        run, _ = await self.chat("请读取工作区文件。", clarify, first=True, reply="请提供文件标识。")
        with self.sessions() as db:
            events = [json.loads(raw) for raw in db.scalars(select(ChatRunEvent.event_json).filter_by(run_id=run.id))]
        summary = next(event["task_progress"] for event in events if event.get("task_progress"))
        self.assertEqual(summary["clarification"], field)
        _, requests = await self.chat("请读取工作区文件 file_id=x。", plan_call("workspace.files.read", {"file_id": "x"}),
                                      reply="文件标记 QZ913。[T1]")
        self.assertEqual(requests[0]["previous_task"]["clarification"], field)
        self.assertNotIn("prior_turn", requests[0])
        self.assertNotIn("previous_task", requests[1])
        self.assertIn("QZ913", json.dumps(requests[1]["execution"]))

    async def test_followup_to_failed_finish_can_resume_without_new_authority(self):
        read = plan_call("workspace.files.read", dict(file_id="x"))
        with patch.object(ToolAdapterRunner, "run", side_effect=ToolExecutionFeedbackError("隐私")):
            run, _ = await self.chat("读取工作区文件 file_id=x。", read, dict(action="finish"), first=True,
                                     reply="未能核实文件。")
        _, requests = await self.chat("x。", read, reply="文件标记 QZ913。[T1]")
        self.assertIn("previous_task", requests[0], json.loads(run.context_json)["stats"]["external_agent_terminal_reason"])
        task = requests[0]["previous_task"]
        self.assertEqual(task["action"], "finish")
        self.assertEqual(task["steps"], [dict(tool_key="workspace.files.read", status="failed", count=1, failures={"tool_execution_failed": 1})])
        self.assertTrue(all(tool["read_only"] for tool in requests[0]["tools"]))
        self.assertNotIn("隐私", json.dumps(requests[0], ensure_ascii=False))
        self.assertFalse(requests[0]["execution"]["observations"])

    async def test_completed_turn_with_independent_failure_keeps_only_real_gap(self):
        query = "请列出工作区文件。"
        ok = plan_call("workspace.files.list")
        failed = plan_call("workspace.files.read", {"file_id": "x"})
        adapter = ToolAdapterRunner.run

        async def fail_only_read(runner, *, definition, call, api_key):
            if call.tool_key == "workspace.files.read":
                raise ToolExecutionFeedbackError("私有错误")
            return await adapter(runner, definition=definition, call=call, api_key=api_key)

        with patch.object(ToolAdapterRunner, "run", fail_only_read):
            run, _ = await self.chat(query, ok, failed, dict(action="finish"), first=True, reply="见文件清单。[T1]")
        stats = json.loads(run.context_json)["stats"]
        self.assertEqual(stats["external_agent_terminal_reason"], "completed")
        self.assertEqual(int(stats["external_agent_unresolved"]), 1)
        current, requests = await self.chat(query, ok, dict(action="finish"), reply="见文件清单。[T1]")
        steps = requests[0]["previous_task"]["steps"]
        self.assertEqual({row["tool_key"] for row in steps if row["status"] != "returned"}, {"workspace.files.read"})
        self.assertNotIn("私有错误", json.dumps(steps, ensure_ascii=False))
        self.assertFalse(requests[0]["execution"]["observations"])
        self.assertEqual(int(json.loads(current.context_json)["stats"]["external_agent_unresolved"]), 0)
        with self.sessions() as db:
            user = db.get(Message, run.user_message_id)
            turn = PreviousChatTurn("chat", current.user_message_id, user.id, user.generation_id,
                                    run.assistant_message_id, run.generation_id)
            executor = SimpleNamespace(user_id=OWNER, project_id=current.project_id,
                                       assistant_message_id=current.assistant_message_id)
            read, listing = "workspace.files.read", "workspace.files.list"
            visible = {key: SimpleNamespace(tool_key=key, read_only=True) for key in (read, listing)}
            args = db, turn, executor, current.id, visible
            self.assertEqual(pending_reads(*args), ([], None))
            self.assertEqual(pending_reads(*args, ranked=[visible[listing]]), ([], None))
            self.assertIsNotNone(pending_reads(*args, ranked=[visible[read]])[1])
            previous = db.get(ChatRun, run.id)
            context = json.loads(previous.context_json)
            del context["stats"]["external_agent_unresolved"]
            previous.context_json = json.dumps(context)
            db.flush()
            self.assertEqual(pending_reads(*args, repeated=True), ([], None))

    async def test_current_user_forbids_tools_after_clarification(self):
        await self.chat("请读取工作区文件。", dict(action="clarify"), first=True, reply="请提供标识。")
        with patch("app.services.tools.previous_turn.pending_reads", side_effect=AssertionError("禁止恢复")):
            _, requests = await self.chat("x。不要调用任何工具。", reply="收到。")
        self.assertFalse(requests)

    def check_scope(self, previous, current):
        executor = SimpleNamespace(user_id=OWNER, project_id=current.project_id,
                                   assistant_message_id=current.assistant_message_id)
        with self.sessions() as db:
            prev = db.get(ChatRun, previous.id)
            user = db.get(Message, previous.user_message_id)
            turn = PreviousChatTurn("chat", current.user_message_id, user.id, user.generation_id,
                                    previous.assistant_message_id, previous.generation_id)
            visible = {"workspace.files.read": SimpleNamespace(read_only=True)}

            def load(snapshot=turn):
                return pending_reads(db, snapshot, executor, current.id, visible)

            self.assertTrue(load()[0])
            events = db.scalars(select(ChatRunEvent).filter_by(run_id=previous.id))
            terminal = next(row for row in events if json.loads(row.event_json)["type"] == "tool_agent_terminal")
            event = json.loads(terminal.event_json)
            for damaged in (dict(event, reason="other"),
                            dict(event, task_progress=dict(event["task_progress"], pending=None))):
                terminal.event_json = json.dumps(damaged)
                db.flush()
                self.assertEqual(load(), ([], None))
                db.rollback()
            # 旧式事件没有摘要，仍须核验相同的明确追问、生成和权限。
            del event["task_progress"]
            terminal.event_json = json.dumps(event)
            db.flush()
            self.assertTrue(load()[0])
            db.rollback()
            self.assertEqual(load(replace(turn, conversation_id="other")), ([], None))
            self.assertEqual(load(replace(turn, assistant_generation_id="other")), ([], None))
            self.assertEqual(load(replace(turn, user_generation_id="other")), ([], None))
            visible["workspace.files.read"].read_only = False
            self.assertEqual(load(), ([], dict(awaiting_input=True, steps=[])))
            visible.clear()
            self.assertEqual(load(), ([], dict(awaiting_input=True, steps=[])))
            for row, field, value in ((prev, "events_pruned_through", 1), (prev, "context_json", "invalid"),
                                      (user, "sequence", user.sequence + 10), (prev, "status", "failed")):
                setattr(row, field, value)
                db.flush()
                self.assertEqual(load(), ([], None))
                db.rollback()


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需隔离 PostgreSQL 校验历史文本投影")
class PostgresProjectionTests(unittest.TestCase):
    def test_invalid_unicode_cannot_abort_chat_transaction(self):
        bind = create_engine(os.environ["TEST_POSTGRES_URL"])
        self.addCleanup(bind.dispose)
        rows = table("previous_turn_fixture", column("payload", Text))
        with Session(bind) as db:
            db.execute(text("CREATE TEMP TABLE previous_turn_fixture (payload text) ON COMMIT DROP"))
            for raw, expected in (("bad", None), (r'{"type":"ok","x":"\u0000"}', None),
                                  (r'{"type":"ok","x":"\ud800"}', None),
                                  (r'{"type":"ok","x":"\ud83d\ude00"}', "ok")):
                with self.subTest(raw=raw):
                    db.execute(rows.insert().values(payload=raw))
                    self.assertEqual(db.scalar(select(_field(db, rows.c.payload, "type"))), expected)
                    db.execute(rows.delete())
