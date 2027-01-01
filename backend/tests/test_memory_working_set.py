"""通过真实 ChatRun、历史预检和 Prompt 治理验证单轮记忆工作集。"""

import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401
from app.core.database import Base
from app.models.attachment import Attachment
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project import Project
from app.models.user import User
from app.models.user_memory import UserMemory
from app.models.user_setting import UserSetting
from app.repositories.message_repo import ContextHistory
from app.schemas.message import ChatRegenerateRequest, ChatStreamRequest
from app.services.chat_context_assembly_service import ChatContextAssemblyService
from app.services.chat_execution_models import ExistingTurnExecutionInput
from app.services.chat_execution_service import ChatExecutionService
from app.services.chat_run_service import ChatRunService
from app.services.chat_stream_service import _summarize_context_details
from app.services.knowledge_index_service import KnowledgeEmbeddingService
from app.services.mcp_resource_service import McpResourceService
from app.services.runtime_lease import utcnow


QUESTION = "我们项目的 PostgreSQL 备份策略如何做恢复演练？"
FACT = "每周日将 PostgreSQL 备份恢复到隔离环境。"


class MemoryWorkingSetTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        engine = create_engine(f"sqlite:///{Path(temporary.name) / 'chat.db'}")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(engine, expire_on_commit=False)
        with self.sessions() as db:
            db.add_all([User(id="u", email="u@example.test"), User(id="v", email="v@example.test")])
            db.flush()
            db.add_all([Project(id=key, user_id="u", name=key) for key in ("p", "q")])
            db.flush()
            db.add_all([Conversation(id=key, user_id="u", project_id="p", model_name="test")
                        for key in ("chat", "other-chat")])
            db.add(UserSetting(user_id="u", knowledge_embedding_model="working-set-test-model",
                knowledge_embedding_dimensions=128))
            db.commit()
        embedding_patch = patch.object(KnowledgeEmbeddingService, "embed_texts")
        self.addCleanup(embedding_patch.stop)
        self.embed = embedding_patch.start()
        self.embed.side_effect = lambda **kwargs: [[1.] + [0.] * 127 for _ in kwargs["texts"]]

    def add_memory(self, id, *, title="PostgreSQL 备份策略", content=FACT, **fields):
        with self.sessions() as db:
            db.add(UserMemory(id=id, user_id="u", title=title, content=content, **fields))
            db.commit()

    def create(self, query, *, conversation_id="chat", **options):
        with self.sessions() as db:
            return ChatRunService(db).create(user=db.get(User, "u"), payload=ChatStreamRequest(
                content=query, conversation_id=conversation_id, **options))

    async def prepare(self, run):
        with self.sessions() as db:
            service = ChatExecutionService(db=db, current_user=db.get(User, run.user_id), manage_prepare_failure=False)
            user_message = db.get(Message, run.user_message_id)
            history = ContextHistory([user_message])
            history.through_message_id = user_message.id
            return await service.prepare_existing_turn_execution(ExistingTurnExecutionInput(
                conversation=db.get(Conversation, run.conversation_id), history_rows=history,
                user_message=user_message, assistant_message=db.get(Message, run.assistant_message_id),
                model_name=None, system_prompt=None, thinking_enabled=False, thinking_budget=None,
                web_search_enabled=False,
                history_mode=json.loads(run.request_json)["payload"].get("history_mode", "complete"),
            ))

    def finish(self, run, *, context=None, status="succeeded", error_code=None):
        with self.sessions() as db:
            service = ChatRunService(db)
            claim = service.claim_next("test-worker")
            self.assertEqual(claim.run_id, run.id)
            if context is not None:
                self.assertTrue(service.append(claim, [{"type": "context_info", "info": {
                    "details": _summarize_context_details(context.context_details),
                }}]))
            self.assertTrue(service.finish(claim, status=status, content="测试回答", error_code=error_code))

    def edit_row(self, model, id, **fields):
        with self.sessions() as db:
            row = db.get(model, id)
            for key, value in fields.items():
                setattr(row, key, value)
            db.commit()

    async def seed_success(self, query=QUESTION):
        run = self.create(query)
        context = await self.prepare(run)
        self.finish(run, context=context)
        self.embed.reset_mock()
        return run, self.diagnostics(context)

    @staticmethod
    def diagnostics(context):
        return context.context_details["memory_retrieval"]

    async def assert_miss(self, run):
        context = await self.prepare(run)
        diagnostics = self.diagnostics(context)
        self.assertEqual(diagnostics["read_decision"], "working_set")
        self.assertEqual(diagnostics["mode"], "behavior_only")
        self.assertFalse(diagnostics["working_set_hit"])
        self.assertEqual(diagnostics["embedding_calls"], 0)
        self.assertTrue(all(row.get("behavior_key") for row in diagnostics["injected"]))
        self.embed.assert_not_awaited()
        return context

    async def test_actual_chat_preflight_selects_one_fact_and_recomputes_behavior(self):
        self.add_memory("backup", memory_type="project", project_id="p")
        self.add_memory("unrelated", title="力学", content="最常用杠杆原理示例。")
        self.add_memory("english", title="回答语言", content="默认用英文回答", memory_type="profile")
        previous, prior = await self.seed_success()
        self.assertEqual({row["id"] for row in prior["injected"]}, {"backup", "unrelated", "english"})
        self.edit_row(UserMemory, "english", is_enabled=False)
        self.add_memory("chinese", title="回答语言", content="默认用中文回答", memory_type="profile")
        current = self.create("展开说说")
        context = await self.prepare(current)
        diagnostics = self.diagnostics(context)
        self.assertEqual(diagnostics["read_decision"], "working_set")
        self.assertTrue(diagnostics["working_set_hit"])
        self.assertEqual(diagnostics["read_rows"], 2)
        self.assertEqual(diagnostics["embedding_calls"], 0)
        self.assertEqual([row["id"] for row in diagnostics["injected"]], ["backup", "chinese"])
        self.assertEqual(diagnostics["injected"][0]["reason"], "working_set")
        self.assertNotIn("lexical_score", diagnostics["injected"][0])
        self.assertNotIn(FACT, json.dumps(diagnostics, ensure_ascii=False))
        self.assertIn(FACT, str(context.history_messages))
        self.assertNotIn("最常用杠杆原理示例。", str(context.history_messages))
        self.embed.assert_not_awaited()
        self.finish(current, context=context)
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, previous.id).status, "succeeded")
            self.assertEqual(json.loads(db.get(ChatRun, current.id).context_json)["details"]["memory_retrieval"], diagnostics)
        await self.assert_miss(self.create("继续"))

    async def test_run_identity_and_generation_are_required(self):
        self.add_memory("backup")
        previous, prior = await self.seed_success()
        self.assertEqual(prior["injected"][0]["id"], "backup")
        alternate = self.create("其他会话", conversation_id="other-chat")
        self.finish(alternate)
        current = self.create("继续")
        for field, value in {
            "user_id": "v", "project_id": "q", "conversation_id": alternate.conversation_id,
            "user_message_id": alternate.user_message_id, "assistant_message_id": alternate.assistant_message_id,
            "generation_id": "older-generation", "status": "failed",
        }.items():
            with self.subTest(field=field):
                self.edit_row(ChatRun, previous.id, **{field: value})
                await self.assert_miss(current)
                self.edit_row(ChatRun, previous.id, **{field: getattr(previous, field)})

    async def test_does_not_cross_failed_or_deleted_turn(self):
        self.add_memory("backup")
        await self.seed_success()
        failed = self.create("恢复步骤再核对一遍")
        self.finish(failed, status="failed")
        current = self.create("继续")
        await self.assert_miss(current)
        with self.sessions() as db:
            service = ChatExecutionService(db=db, current_user=db.get(User, "u"))
            self.assertEqual(service.message_service.bulk_delete_messages("chat", [
                failed.user_message_id, failed.assistant_message_id,
            ]), 2)
        await self.assert_miss(current)

    async def test_current_turn_only_on_either_side_blocks_working_set(self):
        self.add_memory("backup")
        previous, _ = await self.seed_success()
        self.edit_row(Message, previous.assistant_message_id, history_mode="current_turn_only")
        failed = self.create("继续")
        await self.assert_miss(failed)
        self.finish(failed, status="failed", error_code="context_summary_rebuilding")
        with self.sessions() as db:
            current = ChatRunService(db).create(user=db.get(User, "u"), kind="regenerate", payload=ChatRegenerateRequest(
                conversation_id="chat", assistant_message_id=failed.assistant_message_id, history_mode="current_turn_only"))
        self.edit_row(Message, previous.assistant_message_id, history_mode="complete")
        diagnostics = self.diagnostics(await self.prepare(current))
        self.assertEqual(diagnostics["read_reason"], "current_turn_only")
        self.assertEqual(diagnostics["injected"], [])
        self.embed.assert_not_awaited()

    async def test_live_memory_version_scope_eligibility_and_source_are_required(self):
        self.add_memory("backup")
        await self.seed_success()
        current = self.create("继续")
        with self.sessions() as db:
            memory = db.get(UserMemory, "backup")
        for field, value in {
            "version": 2, "is_enabled": False, "status": "revoked", "sensitivity": "sensitive",
            "expires_at": utcnow() - timedelta(days=1), "project_id": "q", "user_id": "v",
            "source_message_ids": "deleted-source", "content": "PostgreSQL api_key: secret-test-value",
        }.items():
            with self.subTest(field=field):
                self.edit_row(UserMemory, "backup", **{field: value})
                await self.assert_miss(current)
                self.edit_row(UserMemory, "backup", **{field: getattr(memory, field)})

    async def test_prior_refusal_or_bad_json_falls_back_to_current_behavior(self):
        self.add_memory("backup")
        self.add_memory("chinese", title="回答语言", content="默认用中文回答", memory_type="profile")
        previous, _ = await self.seed_success()
        current = self.create("继续")
        for refusal in ("这次不要保存。", "本轮不要使用长期记忆。", "这次不要使用之前的记忆。"):
            with self.subTest(refusal=refusal):
                self.edit_row(Message, previous.user_message_id, content=f"{QUESTION}{refusal}")
                context = await self.assert_miss(current)
                self.assertEqual([row["id"] for row in self.diagnostics(context)["injected"]], ["chinese"])
        self.edit_row(Message, previous.user_message_id, content=QUESTION)
        with self.sessions() as db:
            stored = json.loads(db.get(ChatRun, previous.id).context_json)
        injected = stored["details"]["memory_retrieval"]["injected"]
        fact = next(item for item in injected if item["id"] == "backup")
        for field in ("type", "reason"):
            with self.subTest(field=field):
                original = fact[field]
                fact[field] = [original]
                self.edit_row(ChatRun, previous.id, context_json=json.dumps(stored))
                self.assertEqual([row["id"] for row in self.diagnostics(await self.assert_miss(current))["injected"]],
                    ["chinese"])
                fact[field] = original
        self.edit_row(ChatRun, previous.id, context_json="{")
        self.assertTrue(self.diagnostics(await self.assert_miss(current))["working_set_unavailable"])

    async def test_disabled_zero_and_small_memory_budgets(self):
        self.add_memory("backup", content=FACT * 30)
        self.add_memory("chinese", title="回答语言", content="默认用中文回答", memory_type="profile")
        await self.seed_success()
        current = self.create("继续")
        with self.sessions() as db:
            setting = db.scalar(select(UserSetting).where(UserSetting.user_id == "u"))
        self.edit_row(UserSetting, setting.id, memory_enabled=False)
        diagnostics = self.diagnostics(await self.prepare(current))
        self.assertEqual(diagnostics["read_reason"], "memory_disabled")
        self.assertEqual(diagnostics["injected"], [])
        with self.sessions() as db:
            service = ChatExecutionService(db=db, current_user=db.get(User, "u"))
            result = await service.context_assembly_service.build_memory_context(
                SimpleNamespace(memory_enabled=True, memory_max_chars=0), query="继续", continuation=True)
        self.assertEqual(result.diagnostics["read_reason"], "memory_budget_empty")
        self.assertEqual(result.records, [])
        self.assertEqual(result.diagnostics["embedding_calls"], 0)
        self.edit_row(UserSetting, setting.id, memory_enabled=True, memory_max_chars=500)
        context = await self.assert_miss(current)
        self.assertEqual([row["id"] for row in self.diagnostics(context)["injected"]], ["chinese"])
        self.assertLessEqual(self.diagnostics(context)["injected_chars"], 500)

    async def test_requires_previous_direct_lexical_evidence(self):
        self.add_memory("backup")
        self.add_memory("unrelated", title="力学", content="最常用杠杆原理示例。")
        previous, prior = await self.seed_success()
        records = {row["id"]: row for row in prior["injected"]}
        self.assertEqual(records["unrelated"]["reason"], "semantic")
        current = self.create("继续")
        for injected in ([records["unrelated"]], [dict(records["backup"], reason="linked")],
                         [dict(records["backup"], reason="semantic")], [dict(records["backup"], lexical_score=0)]):
            with self.subTest(injected=injected):
                self.edit_row(ChatRun, previous.id, context_json=json.dumps({
                    "details": {"memory_retrieval": {"injected": injected}},
                }))
                await self.assert_miss(current)

    async def test_multiple_actual_facts_survive_one_turn_without_embedding(self):
        facts = {
            "archive": "PostgreSQL 备份保存十四天。",
            "verify": "PostgreSQL 恢复后比对订单总数。",
            "host": "PostgreSQL 演练使用备用主机。",
            "time": "PostgreSQL 恢复窗口为凌晨两点。",
            "audit": "PostgreSQL 备份需登记审计编号。",
        }
        for key, text in facts.items():
            self.add_memory(key, title=key, content=text, project_id="p" if key == "host" else None)
        _, prior = await self.seed_success()
        self.assertEqual({row["id"] for row in prior["injected"]}, set(facts))
        current = self.create("继续")
        context = await self.prepare(current)
        records = self.diagnostics(context)["injected"]
        self.assertEqual({row["id"] for row in records}, set(facts))
        for row in records:
            self.assertEqual(row["project_id"], "p" if row["id"] == "host" else None)
            self.assertIn(facts[row["id"]], str(context.history_messages))
        self.finish(current, context=context)
        await self.assert_miss(self.create("展开说说"))

    async def test_current_budget_reserves_behavior_and_drops_whole_facts(self):
        from app.services.memory_injection_policy import MULTI_FACT_LIMIT

        for index in range(MULTI_FACT_LIMIT):
            self.add_memory(str(index), title=str(index), content=f"PostgreSQL 备份策略 {index}。" + "保留" * 75)
        _, prior = await self.seed_success()
        self.assertEqual(len(prior["injected"]), MULTI_FACT_LIMIT)
        self.add_memory("english", title="回答语言", content="默认用英文回答", memory_type="profile")
        with self.sessions.begin() as db:
            db.scalar(select(UserSetting).where(UserSetting.user_id == "u")).memory_max_chars = 500
        context = await self.prepare(self.create("继续"))
        diagnostics = self.diagnostics(context)
        self.assertLessEqual(diagnostics["injected_chars"], 500)
        records = diagnostics["injected"]
        self.assertLess(len(records), MULTI_FACT_LIMIT)
        self.assertGreater(len(records), 1)
        self.assertEqual(records[-1]["id"], "english")
        self.assertEqual(str(context.history_messages).count("保留" * 75), len(records) - 1)
        self.embed.assert_not_awaited()

    async def test_revoke_edit_and_project_override_do_not_substitute_new_values(self):
        for key in ("archive", "audit", "verify", "time"):
            self.add_memory(key, title=key, content=f"PostgreSQL 备份策略 {key} 原值。")
        _, prior = await self.seed_success()
        self.assertEqual(len(prior["injected"]), 4)
        self.edit_row(UserMemory, "audit", status="revoked")
        self.edit_row(UserMemory, "verify", version=2, content="PostgreSQL 备份核验新值。")
        self.add_memory("override", title="time", content="新窗口在晚上。", project_id="p", fact_key="fact:time")
        self.add_memory("other", title="archive", content="其他项目。", project_id="q")
        context = await self.prepare(self.create("继续"))
        self.assertEqual([row["id"] for row in self.diagnostics(context)["injected"]], ["archive"])
        self.assertIn("archive 原值", str(context.history_messages))
        for text in ("audit 原值", "verify 原值", "核验新值", "time 原值", "新窗口", "其他项目"):
            self.assertNotIn(text, str(context.history_messages))
        self.embed.assert_not_awaited()

    async def test_new_override_after_retrieval_blocks_stale_prompt(self):
        self.add_memory("backup")
        await self.seed_success()
        original = ChatContextAssemblyService.refresh_summary

        async def override(service, assembly):
            self.assertTrue(assembly.memory_bundle.diagnostics["working_set_hit"])
            self.add_memory("new", project_id="p", content="新窗口在晚上。")
            await original(service, assembly)

        with patch.object(ChatContextAssemblyService, "refresh_summary", override):
            context = await self.prepare(self.create("继续"))
        self.assertEqual(self.diagnostics(context)["dropped_at_prompt_recheck"], 1)
        self.assertEqual(self.diagnostics(context)["injected"], [])
        self.assertNotIn(FACT, str(context.history_messages))
        self.assertNotIn("新窗口", str(context.history_messages))
        self.embed.assert_not_awaited()

    async def test_prompt_recheck_removes_memory_revoked_after_working_set_read(self):
        self.add_memory("backup")
        await self.seed_success()
        original = ChatContextAssemblyService.refresh_summary

        async def revoke_after_retrieval(service, assembly):
            self.assertTrue(assembly.memory_bundle.diagnostics["working_set_hit"])
            self.edit_row(UserMemory, "backup", is_enabled=False)
            await original(service, assembly)

        with patch.object(ChatContextAssemblyService, "refresh_summary", revoke_after_retrieval):
            context = await self.prepare(self.create("继续"))
        self.assertEqual(self.diagnostics(context)["dropped_at_prompt_recheck"], 1)
        self.assertEqual(self.diagnostics(context)["injected"], [])
        self.assertNotIn(FACT, str(context.history_messages))
        self.embed.assert_not_awaited()

    async def test_topic_switch_and_new_evidence_use_normal_retrieval(self):
        self.add_memory("backup")
        self.add_memory("queue", title="Kafka 消费者设置", content="Kafka 消费者默认批量读取。")
        await self.seed_success()
        for query, evidence in (("继续说说 Kafka 消费者设置", None), ("继续", "attachment"), ("继续", "mcp")):
            with self.subTest(evidence=evidence):
                options = {"mcp_resources": [{"server_id": "test", "uri": "test:/notes"}]} if evidence == "mcp" else {}
                current = self.create(query, **options)
                if evidence == "attachment":
                    with self.sessions() as db:
                        db.add(Attachment(message_id=current.user_message_id, kind="file", file_name="notes.txt",
                            storage_path="", parsed_text="本轮附件正文"))
                        db.commit()
                with patch.object(McpResourceService, "build_sources", return_value=([], [])), \
                        patch.object(McpResourceService, "revalidate"):
                    context = await self.prepare(current)
                diagnostics = self.diagnostics(context)
                self.assertEqual(diagnostics["read_decision"], "relevant")
                self.assertEqual(diagnostics["embedding_calls"], 1)
                self.assertEqual(self.embed.await_args.kwargs["texts"][0], query)
                self.finish(current, context=context)
