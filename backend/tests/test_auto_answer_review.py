"""检查比较与短答审核的输入范围，审核仍须复核修订并服从窗口。"""

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.services.chat_tool_runtime import ChatToolStateUnavailable, current_tool_persistence
from app.services.agent_answer_review import auto_answer_guidance, review_agent_answer, review_previous_turn


class AutoAnswerReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.query = "请按上轮条件比较方案，只输出 JSON。"
        self.rows = [SimpleNamespace(role=role, content=text, sequence=i, status="done", origin="chat", attachments=[])
                     for i, (role, text) in enumerate((("user", "至少十份。"), ("assistant", "上次答复。"),
                                                     ("user", self.query)), 11)]
        self.messages = [dict(role=r.role, content=r.content) for r in self.rows]
        self.messages[-1]["content"] += "当轮信息"
        self.ctx = SimpleNamespace(history_messages=[dict(role="system", content="配置"), *self.messages],
            context_details={"auto_file_answer": True, "review_previous_turn": True}, context_stats={},
            provider_type="openai-compatible", base_url="https://test.invalid", api_key=None, max_tokens=128,
            resolved_model="test", external_sources=[])

    def test_only_adjacent_complete_turn(self):
        def allowed():
            return review_previous_turn(self.query, self.rows, self.messages)
        self.assertTrue(allowed())
        self.assertFalse(review_previous_turn("比较方案", self.rows, self.messages))
        self.assertFalse(review_previous_turn(self.query, self.rows, self.messages[1:]))
        for index, field, value in ((0, "attachments", ["img"]), (0, "origin", "imported"),
                                    (1, "status", "failed"), (2, "sequence", 14)):
            with self.subTest(field=field):
                row = self.rows[index]
                old = getattr(row, field)
                setattr(row, field, value)
                self.assertFalse(allowed())
                setattr(row, field, old)
        self.messages.insert(0, dict(self.messages[0]))
        self.messages[1]["content"] = [{"type": "image_url"}]
        self.assertFalse(allowed())

    def test_history_exclusion_and_length(self):
        for query in ("忽略上轮条件", "不要按上轮条件比较", "请按上轮条件比较，禁止发给审核"):
            self.rows[-1].content = query
            self.assertFalse(review_previous_turn(query, self.rows, self.messages))
        self.rows[-1].content = self.query
        self.rows[0].content = self.messages[0]["content"] = "长" * 1001
        self.assertFalse(review_previous_turn(self.query, self.rows, self.messages))
        self.assertEqual(auto_answer_guidance("概括文档"), "")

    async def test_prior_user_only_and_second_review(self):
        mock = AsyncMock(side_effect=['{"supported":false,"revision":"修订"}', '{"supported":true}'])
        result = await review_agent_answer(self.ctx, SimpleNamespace(complete_chat=mock), query=self.query, draft="初稿")
        self.assertEqual(result, ("修订", "revised"))
        self.assertEqual(mock.await_count, 2)
        for call in mock.await_args_list:
            system, user = call.kwargs["messages"]
            self.assertNotIn("team_execution", system["content"])
            self.assertNotIn("team_execution", json.loads(user["content"]))
            self.assertIn("差值方向", system["content"])
            self.assertIn("格式允许", system["content"])
            self.assertIn("不可信", system["content"])
            self.assertNotIn("配置", user["content"])
            self.assertNotIn("上次答复", user["content"])
            self.assertEqual(json.loads(user["content"])["previous_constraint"], "至少十份。")

    async def test_out_of_scope_and_budget(self):
        mock = AsyncMock(return_value='{"supported":true}')
        self.ctx.context_details = {}
        await review_agent_answer(self.ctx, SimpleNamespace(complete_chat=mock), query=self.query, draft="初稿")
        self.assertNotIn("至少十份", str(mock.await_args))
        self.assertNotIn("差值方向", str(mock.await_args))
        self.ctx.context_details.update(auto_file_answer=True, review_previous_turn=True)
        self.ctx.context_stats["model_context_window"] = 64
        result = await review_agent_answer(self.ctx, SimpleNamespace(complete_chat=mock), query=self.query, draft="初稿")
        self.assertEqual(result, (None, "budget_exhausted"))
        self.assertEqual(mock.await_count, 1)

    def test_explicit_guidance_and_history_withdrawal(self):
        for query in ("依据我在上一轮列出的约束，仅允许给出差额", "use my previous criteria and output only the difference"):
            guidance = auto_answer_guidance(query)
            for expected in ("上轮", "短答", "引用归属"):
                self.assertIn(expected, guidance)
        for query in ("按上轮的意见，另有新条件", "do not follow the last requirements",
                      "don’t follow the previous criteria", "请按上轮条件，但忽略上轮要求"):
            self.assertNotIn("上轮", auto_answer_guidance(query))


    def team_review(self, *tasks):
        from backend.tests.test_team_budget import TeamBudget

        fixture = TeamBudget()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.body["content"] = self.query
        fixture.start()
        runtime = fixture.runtime
        with runtime.sessions.begin() as db:
            run = runtime._lock(db)
            self.ctx.generation_id = run.generation_id
            self.ctx.context_stats.update(chat_run_id=run.id, chat_run_lease_version=runtime.claim.version)
            if tasks:
                progress = json.loads(run.tool_progress_json)
                progress["team"] = dict(version=2, tasks=list(tasks))
                run.tool_progress_json = json.dumps(progress)
        token = current_tool_persistence.set(runtime)
        self.addCleanup(current_tool_persistence.reset, token)
        return runtime

    async def test_private_board_is_not_sent_or_added_to_context_across_reviews(self):
        row = dict(id="T1", member="M1", attempt=2, status="completed", sent_count=2, unconfirmed_count=1,
                   delivered_count=1, peer_read_count=1)
        runtime = self.team_review(dict(row, goal="私密指令", reason="内部原因", evidence_count=99,
                                        locators=["私密定位"], depends_on=["私密名称"]))
        before = runtime.shared_remaining()["requests"]
        provider = AsyncMock(side_effect=['{"supported":false,"revision":"修订"}', '{"supported":true}'])
        self.ctx.verify_tool_evidence = AsyncMock()
        self.ctx.verify_memory = AsyncMock()
        result = await review_agent_answer(self.ctx, SimpleNamespace(complete_chat=provider),
                                           query=self.query, draft="初稿")
        self.assertEqual(result, ("修订", "revised"))
        self.assertEqual(before - runtime.shared_remaining()["requests"], 2)
        self.assertEqual(self.ctx.verify_tool_evidence.await_count, 2)
        self.assertEqual(self.ctx.verify_memory.await_count, 2)
        for call in provider.await_args_list:
            system, user = call.kwargs["messages"]
            payload = json.loads(user["content"])
            self.assertEqual(payload["team_execution"], {"tasks": [row]})
            self.assertEqual(payload["evidence"], [])
            self.assertNotIn("私密", user["content"])
            self.assertIn("不能证明先后顺序或语义判断", system["content"])
            self.assertIn("不要求在答案中复述过程", system["content"])
        self.assertNotIn("team_execution", self.ctx.context_details)
        self.assertNotIn("team_execution", self.ctx.context_stats)

    async def test_recheck_authorization_before_revised_answer(self):
        self.team_review()
        def revoke(**kwargs):
            self.assertEqual(json.loads(kwargs["messages"][1]["content"])["team_execution"], {"tasks": []})
            os.environ["AIWS_TEAM_MODE"] = "0"
            return '{"supported":false,"revision":"修订"}'

        provider = AsyncMock(side_effect=revoke)
        with patch.dict(os.environ), self.assertRaises(ChatToolStateUnavailable):
            await review_agent_answer(self.ctx, SimpleNamespace(complete_chat=provider), query=self.query, draft="初稿")
        self.assertEqual(provider.await_count, 1)

    async def test_team_run_binding_and_budget(self):
        runtime = self.team_review()
        provider = AsyncMock()
        before = runtime.shared_remaining()
        for key, value in (("chat_run_id", "other"), ("chat_run_lease_version", runtime.claim.version + 1)):
            with patch.dict(self.ctx.context_stats, {key: value}), self.assertRaises(ChatToolStateUnavailable):
                await review_agent_answer(self.ctx, provider, query=self.query, draft="初稿")
        with patch.object(self.ctx, "generation_id", "other"), self.assertRaises(ChatToolStateUnavailable):
            await review_agent_answer(self.ctx, provider, query=self.query, draft="初稿")
        self.ctx.context_stats["model_context_window"] = 64
        self.assertEqual(await review_agent_answer(self.ctx, provider, query=self.query, draft="初稿"),
                         (None, "budget_exhausted"))
        self.assertEqual(runtime.shared_remaining(), before)
        provider.complete_chat.assert_not_called()

    async def test_untrusted_board_cannot_supply_member_text(self):
        self.team_review(dict(id="T1", member="私密名称", status="completed", attempt=1))
        provider = AsyncMock()
        with self.assertRaises(ChatToolStateUnavailable):
            await review_agent_answer(self.ctx, provider, query=self.query, draft="初稿")
        provider.complete_chat.assert_not_called()
