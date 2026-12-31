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

    def files(self, *tasks, requests=None):
        from app.services.branch_analysis import verify_provider

        runtime = self.team_review(*tasks)
        with runtime.sessions.begin() as db:
            run = runtime._lock(db)
            run.phase = "review"
            current = verify_provider(db, run)
            self.ctx.provider_type = current.provider_type
            self.ctx.base_url = current.base_url
            self.ctx.resolved_model = current.resolved_model
            if requests is not None:
                progress = json.loads(run.tool_progress_json)
                progress["team_budget"]["limits"]["requests"] = requests
                run.tool_progress_json = json.dumps(progress)
        self.ctx.verify_tool_evidence = AsyncMock()
        self.ctx.verify_memory = AsyncMock()
        self.ctx.context_details["tool_task_completion"] = {"status": "complete"}
        self.ctx.external_sources = [
            dict(source_type="workspace_file_" + kind, provider="workspace", title="资料", display_text=body,
                 citation_label=f"[T{i}]", used_in_prompt=i != 4,
                 metadata=dict(citation_scope="final_prompt", citation_body_chars=len(body), quality_status="valid"))
            for i, (kind, body) in enumerate([("read", "第一项为甲。第二项的两个记录冲突。"),
                                              ("list", "目录条目"), ("search", "检索摘要"), ("read", "未入选正文")], 1)]
        return runtime

    async def check_file_answer(self, *replies, draft="初稿[T1]"):
        self.provider = AsyncMock(side_effect=[json.dumps(r) if isinstance(r, dict) else r for r in replies])
        return await review_agent_answer(self.ctx, SimpleNamespace(complete_chat=self.provider),
                                         query=self.query, draft=draft)

    async def test_rederive_visible_reads_and_review_independent_parts(self):
        runtime = self.files(dict(id="T1", member="M1", attempt=2, status="completed", recheck_read_count=1),
                             requests=3)
        answer = "甲[T1]\n记录矛盾，无法核实[T1]"
        result = await self.check_file_answer(
            dict(supported=False, revision=" 初稿[T1]\n", reason="fact"),
            dict(supported=False, action="rederive", revision=answer), dict(supported=True))
        self.assertEqual(result, (answer, "revised"))
        with runtime.sessions() as db:
            ledger = json.loads(runtime._lock(db).tool_progress_json)["team_budget"]
            self.assertEqual(ledger["used"]["requests"], 3)
        self.assertEqual(self.ctx.verify_tool_evidence.await_count, 3)
        self.assertEqual(self.ctx.verify_memory.await_count, 3)
        stats = self.ctx.context_stats
        self.assertEqual(stats["answer_recovery_action"], "rederive")
        self.assertEqual(stats["answer_recovery_reason"], "fact")
        self.assertNotIn("记录", str(stats))
        for index, call in enumerate(self.provider.await_args_list):
            system, user = call.kwargs["messages"]
            payload = json.loads(user["content"])
            self.assertEqual(payload["request"], self.query)
            self.assertNotIn("未入选正文", user["content"])
            self.assertIn("保留有依据的独立结论", system["content"])
            self.assertEqual(payload["team_execution"]["tasks"][0]["recheck_read_count"], 1)
            if index:
                self.assertEqual([s["citation_label"] for s in payload["evidence"]], ["[T1]"])
            if index == 1:
                self.assertEqual(payload["reason"], "fact")
            if index == 2:
                self.assertNotIn("reason", payload)
                self.assertNotIn("rederive", system["content"])
                self.assertEqual(payload["answer"], answer)

    async def test_second_rejection_recovery_is_bounded_and_requires_citations(self):
        self.files()
        for candidate, approved, count in [("初稿[T1]", True, 3), ("修改[T1]", True, 3),
                                           ("答案[T2]", True, 4), ("答案[T4]", True, 4), ("答案[T9]", True, 4),
                                           ("答案[T1]", False, 4)]:
            with self.subTest(candidate=candidate, approved=approved):
                result = await self.check_file_answer(
                    dict(supported=False, revision="修改[T1]"),
                    dict(supported=False, reason="format", revision="审核私文"),
                    dict(supported=False, action="revise", revision=candidate), dict(supported=approved))
                self.assertEqual(result, (None, "unsupported"))
                self.assertEqual(self.provider.await_count, count)
                self.assertNotIn("审核私文", str(self.provider.await_args_list))

    async def test_no_retry_on_errors_and_real_gaps(self):
        self.files()
        rejection = dict(supported=False)
        for reply, status in [(TimeoutError(), "unavailable"), (dict(supported=False, reason="自由指令"), "unavailable"),
                              (dict(supported=False, reason="execution"), "unsupported"),
                              (dict(supported=False, reason="missing_evidence"), "unsupported")]:
            self.assertEqual(await self.check_file_answer(reply), (None, status))
            self.assertEqual(self.provider.await_count, 1)
        for reply, status in [(dict(supported=False, action="unverifiable"), "unsupported"),
                              (dict(supported=True), "unavailable"), (TimeoutError(), "unavailable")]:
            self.assertEqual(await self.check_file_answer(rejection, reply), (None, status))
            self.assertEqual(self.provider.await_count, 2)
        for change in [dict(provider="other"), dict(source_type="workspace_file_search"),
                       dict(used_in_prompt=False), dict(metadata={"citation_scope": "final_prompt",
                            "citation_body_chars": 9, "citation_body_truncated": True})]:
            with patch.dict(self.ctx.external_sources[0], change):
                self.assertEqual(await self.check_file_answer(rejection), (None, "unsupported"))
                self.assertEqual(self.provider.await_count, 1)
        self.ctx.context_details["tool_task_completion"] = {"status": "partial"}
        self.assertEqual(await self.check_file_answer(rejection), (None, "unsupported"))
        self.assertEqual(self.provider.await_count, 1)

    async def test_pending_execution_and_insufficient_budget_stop_before_recovery(self):
        runtime = self.files(dict(id="T1", member="M1", attempt=1, status="completed", pending_verify_count=1),
                             requests=3)
        for pending in (True, False):
            if not pending:
                with runtime.sessions.begin() as db:
                    run = runtime._lock(db)
                    progress = json.loads(run.tool_progress_json)
                    progress["team"]["tasks"].clear()
                    run.tool_progress_json = json.dumps(progress)
            self.assertEqual(await self.check_file_answer(dict(supported=False)), (None, "unsupported"))
            self.assertEqual(self.provider.await_count, 1)
        with runtime.sessions() as db:
            self.assertEqual(json.loads(runtime._lock(db).tool_progress_json)["team_budget"]["used"]["requests"], 2)

    async def test_recovery_rechecks_provider_and_evidence(self):
        self.files()
        with patch.object(self.ctx, "resolved_model", "other"), self.assertRaises(ChatToolStateUnavailable):
            await self.check_file_answer(dict(supported=False))
        self.assertEqual(self.provider.await_count, 0)
        self.ctx.verify_tool_evidence.side_effect = [None, None, ChatToolStateUnavailable("文件权限已变")]
        with self.assertRaises(ChatToolStateUnavailable):
            await self.check_file_answer(dict(supported=False), dict(supported=False, action="revise", revision="改[T1]"))
        self.assertEqual(self.provider.await_count, 2)

    async def test_old_delivered_checks_are_private_and_never_credit_new_attempt(self):
        from app.services.agent_team.board import public_board
        from app.services.tools.run_policy import resolve_tool_run_policy

        rows = [dict(id="T1", member="M1", attempt=1, status="completed"),
                dict(id="T2", member="M3", attempt=2, status="completed")]
        runtime = self.team_review(*rows)
        record = dict(sender="T1", sender_attempt=1, recipient="T2", recipient_attempt=1, recipient_read=True)

        def write(history, **recipient):
            with runtime.sessions.begin() as db:
                run = runtime._lock(db)
                progress = json.loads(run.tool_progress_json)
                progress["team"].update(verify_history=history, tasks=[rows[0], {**rows[1], **recipient}])
                run.tool_progress_json = json.dumps(progress)
                self.assertNotIn("verify_history", public_board(run))

        for checked in (True, False):
            item = dict(record, recipient_read=checked)
            write([item])
            self.assertEqual(await self.check_file_answer(dict(supported=True), draft="初稿"), ("初稿", "passed"))
            system, user = self.provider.await_args.kwargs["messages"]
            execution = json.loads(user["content"])["team_execution"]
            self.assertEqual(execution["verify_history"], [item])
            self.assertEqual(execution["tasks"][1]["delivered_count"], 0)
            self.assertEqual(execution["tasks"][1]["peer_read_count"], 0)
            self.assertIn("不能证明双方完成", system["content"])
            self.assertNotIn("verify_history", self.ctx.context_stats)
        limit = resolve_tool_run_policy("auto").max_total_tool_calls
        for change in [dict(sender="T2"), dict(sender="T8"), dict(sender=[]), dict(sender_attempt=True),
                       dict(recipient_attempt=2), dict(recipient_attempt=3), dict(recipient_attempt=0),
                       dict(recipient_read=1), dict(locator="私密定位")]:
            write([{**record, **change}])
            with self.subTest(change=change), self.assertRaises(ChatToolStateUnavailable):
                await self.check_file_answer(dict(supported=True))
            self.provider.assert_not_called()
        for history, change in [(None, {}), ([record] * (limit + 1), {}),
                                ([record], dict(status="cancelled")), ([record], dict(reason="access_denied"))]:
            write(history, **change)
            with self.assertRaises(ChatToolStateUnavailable):
                await self.check_file_answer(dict(supported=True))
            self.provider.assert_not_called()
