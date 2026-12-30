"""检查比较与短答审核的输入范围，审核仍须复核修订并服从窗口。"""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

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
