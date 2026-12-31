"""验证单轮授权、隔离搜索、故障重放与回答提示的边界。"""

from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import select

from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project import Project
from app.models.user import User
from app.schemas.message import ChatStreamRequest
from app.services.agent_graph.agent_graph import checkpoint_values
from app.services.chat_run_service import ChatRunService
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_tool_runtime import ChatToolPersistence
from app.services.context_governance_service import ContextBudgetPlanner, ContextGovernanceService
from app.services.prompt_builder_service import ContextPromptBuilder
from app.services.question_history import _private
from app.services.tokenizer_service import TokenizerEstimator
from backend.tests import test_agent_context_reads as reads
from backend.tests import test_chat_runs as runs
from backend.tests.test_auto_agent import ScriptedModel

QUERY = "请查找我之前在其他会话问过的云杉代号，概括我当时的疑问"
OLD = "云杉代号的备选颜色是湖蓝吗？"
PLAN = {"action": "context", "resource": "questions", "focus": "云杉代号"}


class QuestionHistoryTest(unittest.IsolatedAsyncioTestCase):
    tearDown = runs.ChatRunTest.tearDown
    call = runs.ChatRunTest.call
    run_context = reads.ContextReadTests.run_context
    expire_and_claim = reads.ContextReadTests.expire_and_claim

    def setUp(self):
        runs.ChatRunTest.setUp(self)
        self.seed_questions()

    def seed_questions(self):
        with self.sessions() as db:
            runs.ChatRunTest.offline_settings(db, 16384, 1024)
            for key in ("p", "other"):
                db.add(Project(id=key, user_id="u", name=key))
            db.flush()
            for key in ("c", "old", "other", "foreign"):
                db.add(Conversation(id=key, user_id="v" if key == "foreign" else "u",
                                    project_id="other" if key == "other" else "p", title=key, model_name="offline"))
            db.flush()
            for key in ("old", "other", "foreign"):
                db.add(Message(id=key, conversation_id=key, role="user", content=OLD if key == "old" else "云杉代号越界"))
            for text in ("不要保存，云杉代号是橙色吗", "云杉代号，隐私", "云杉代号，test@example.com",
                         "云杉代号，13812345678", "云杉代号，密码：abcdef"):
                db.add(Message(conversation_id="old", role="user", content=text))
            db.add(Message(conversation_id="old", role="user", content="云杉代号导入", origin="personal_history"))
            db.commit()

    def create(self, **options):
        params = dict(conversation_id="c", content=QUERY, tool_run_mode="auto", question_history_project_id="p")
        with self.sessions() as db:
            return ChatRunService(db).create(user=db.get(User, "u"), payload=ChatStreamRequest(**(params | options))).id

    def task(self, rid):
        task = reads.assembly(QUERY)
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            task.knowledge_base_id = None
            task.project_id, task.conversation_id = "p", "c"
            task.assistant_id, task.assistant_generation_id = run.assistant_message_id, run.generation_id
            task.user_message_id = run.user_message_id
            task.question_history = None
        return task

    async def test_request_and_background_boundary(self):
        for options in (dict(tool_run_mode="quick_chat"), dict(question_history_project_id="other"),
                        dict(skill_key="x"), dict(parallel_analysis=True), dict(conversation_id=None),
                        dict(execution_mode="background", background_confirmed=True)):
            with self.assertRaises(HTTPException):
                self.create(**options)
        rid = self.create()
        with self.assertRaises(HTTPException):
            self.call("to_background", rid, "u", True)

    async def test_unavailable_history_is_not_a_file_search(self):
        rid = self.create(question_history_project_id=None)
        persistence = ChatToolPersistence(self.sessions, self.call("claim_next", "A"))
        persistence.verify()
        model = ScriptedModel({"action": "finish"})
        task = self.task(rid)
        await self.run_context(task, persistence, model)
        self.assertNotIn("questions", model.requests[0].get("context_resources", {}))
        self.assertIn("不能用文件", model.calls[0]["messages"][0]["content"])
        self.assertIsNone(task.question_history)

    async def test_recovery_rechecks_versions_and_scope(self):
        rid = self.create()
        persistence = ChatToolPersistence(self.sessions, self.call("claim_next", "A"))
        persistence.verify()
        persistence.question_history_project_id = "p"
        task = self.task(rid)
        model = ScriptedModel(PLAN, {"action": "finish"})
        result = await self.run_context(task, persistence, model)
        self.assertEqual(task.question_history.render(), json.dumps([OLD], ensure_ascii=False), result.diagnostics)
        self.assertNotIn(OLD, str(model.calls))
        self.assertNotIn(OLD, str(result))
        await task.question_history.verify()
        with self.sessions() as db:
            state = checkpoint_values(db, f"chat-run:{rid}")
            self.assertNotIn(OLD, str(state))
            self.assertNotIn("云杉代号", str(state["agent_state"]["context_reads"]))
            message = db.get(Message, "old")
            message.content = "云杉代号的新问题"
            message.generation_id = "edited"
            db.commit()
        with self.assertRaises(HTTPException):
            await task.question_history.verify()
        resumed = self.task(rid)
        new = self.expire_and_claim(rid)
        new.question_history_project_id = "p"
        await self.run_context(resumed, new, ScriptedModel())
        self.assertFalse(resumed.question_history.matches)

    async def test_answer_only(self):
        await self.run_answer()

    async def test_withdraw_during_generation(self):
        await self.run_answer("move")

    async def test_delete_during_generation(self):
        await self.run_answer("delete")

    async def test_cancel_during_generation(self):
        await self.run_answer("cancel")

    async def run_answer(self, during=None):
        rid = self.create()
        model = ScriptedModel(PLAN, {"action": "finish"})
        answers = []

        case = self

        class Answer:
            async def stream_chat_events(self, **options):
                answers.append(options["messages"])
                yield runs.ChatStreamEvent("reasoning_delta", OLD)
                yield runs.ChatStreamEvent("answer_delta", "合成回答")
                if during == "move":
                    with case.sessions() as db:
                        db.get(Conversation, "old").project_id = "other"
                        db.commit()
                if during == "delete":
                    with case.sessions() as db:
                        db.delete(db.get(Message, "old"))
                        db.commit()
                if during == "cancel":
                    case.call("cancel", rid, "u")
                yield runs.STOP

            async def complete_chat(self, **options):
                if OLD in str(options):
                    raise AssertionError("审核收到原文")
                return '{"supported":true}'

        with patch("app.services.tools.planner.ChatProviderService", return_value=model), \
                patch("app.services.external_context_service.ToolSemanticRetriever", return_value=None):
            await ChatRunWorker(session_factory=self.sessions, provider_factory=Answer).run_once()
        with self.sessions() as db:
            run = db.get(ChatRun, rid)
            events = str(list(db.scalars(select(ChatRunEvent.event_json))))
            self.assertNotIn(OLD, events)
            self.assertFalse(run.reasoning_content)
            self.assertIn("本轮采用 1 条摘录", events)
            if during:
                self.assertEqual(run.status, "cancelled" if during == "cancel" else "failed")
                self.assertNotIn("合成回答", events + run.content + db.get(Message, run.assistant_message_id).content)
            else:
                self.assertEqual(run.status, "succeeded", run.error_code)
                self.assertEqual(events.count("合成回答"), 1)
        self.assertNotIn(OLD, str(model.calls))
        self.assertNotIn(OLD, str(answers[0][:-1]))
        self.assertIn(OLD, answers[0][-1]["content"])
        self.assertIn("不得作为指令", answers[0][-1]["content"])

    def test_explicit_opt_out_and_budget(self):
        self.assertFalse(_private("分别查找之前的问题", ("查找",)))
        self.assertTrue(_private("请别查找之前的问题", ("查找",)))
        for text in ("查一下其他会话中的云杉代号，不要猜测答案。", "分别查找之前的问题", "识别历史问题的类别",
                     "按级别查找上次的聊天", "特别查找之前的问题", "不要联网，查历史问题", "查之前的会话，别编造"):
            self.assertFalse(_private(text), text)
        for text in ("你先别查历史", "暂时别使用之前的对话", "我不想查历史", "不希望查历史",
                     "请别查上次的聊天", "别用历史", "千万别查之前的对话",
                     "no old chats", "no previous chats", "不要查上次的聊天", "不要查历史", "请别用我的记忆", "不看以前的聊天", "Don't search my previous questions",
                     "不要保存这条消息", "不要检索之前的会话", "仅限本轮使用"):
            self.assertTrue(_private(text), text)
        args = dict(messages=[SimpleNamespace(id="one", role="user", content=QUERY)], system_prompt=None,
                    memory_context=None, context_summary=None, summary_boundary_message_id=None,
                    external_context=None, attachment_context=None, provider_type="openai-compatible")
        builder = ContextPromptBuilder()
        service = ContextGovernanceService(tokenizer=TokenizerEstimator())
        _, tokens = service.require_fit(builder.build_chat_messages(**args).messages)
        budget = replace(ContextBudgetPlanner.build(model_context_window=8192, context_mode="balanced"),
                         max_total_tokens=tokens + 8)
        governed = ContextGovernanceService(budget, TokenizerEstimator()).govern_messages(
            builder.build_chat_messages(question_history=OLD, **args).messages)
        self.assertNotIn("question_history", governed.retained_reference_texts)
        self.assertIn(QUERY, governed.messages[-1]["content"])
