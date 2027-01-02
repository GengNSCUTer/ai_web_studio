"""跟进候选、证据、去重与事务内交付的定向测试。"""

from datetime import timedelta
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.models.agent_runtime import FileRevision
from app.models.chat_run import ChatRun
from app.models.message import Message
from app.models.personal import FollowupCheck, FollowupState, PersonalTask
from app.models.project_file import ProjectFile
from app.services.followup_context import historical_sources
from app.services.followup_decision import decide, evaluate_candidate, repair_instruction
from app.services.followup_service import _merge, recent_context, settle
from app.services.workspace_file_provenance import ensure_current_revision
from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup_learning import MethodFixture


TEXT = "A 2.0 新增中文表格离线识别。尚未进行本地测试。"
SOURCE = dict(label="T1", title="版本记录", file_id="selected", text=TEXT, revision_id="r1", url=None)
EVENT = dict(subject="A", version="2.0", fact="新增离线识别", condition="断网环境",
             impact="此前依赖在线接口", next_step="先用旧样例复测", evidence=[dict(label="T1", quote="新增中文表格离线识别")])
NOTICE = dict(action="notify", reason="离线识别已有发布说明", events=[EVENT])


def candidate(data=NOTICE, sources=None):
    sources = [SOURCE] if sources is None else sources
    return decide(json.dumps(data, ensure_ascii=False), sources)


class DecisionTests(unittest.TestCase):
    def test_actions_and_exact_quote(self):
        self.assertEqual(candidate()["outcome"], "notify")
        self.assertEqual(candidate({**NOTICE, "action": "prepare"})["outcome"], "prepare")
        quiet = dict(action="quiet", reason="只改了配色", events=[])
        self.assertEqual(candidate(quiet)["outcome"], "quiet")
        for sources in ([], [SOURCE, SOURCE], [dict(label="T1", text="  ")]):
            self.assertEqual(candidate(quiet, sources)["outcome"], "incomplete")
        for label, quote in (("T2", "新增中文表格离线识别"), ("[T1]", "新增中文表格离线识别"),
                             ("T1", "新增中文表格 离线识别"), ("T1", " "), ("T1", "旧结论")):
            event = {**EVENT, "evidence": [dict(label=label, quote=quote)]}
            self.assertEqual(candidate({**NOTICE, "events": [event]})["outcome"], "incomplete")

    def test_evidence_can_warrant_preparation_before_notification(self):
        event = dict(EVENT, next_step="核实是否支持所需环境")
        pending = candidate(dict(action="prepare", reason="有实质变化，尚待确认", events=[event]))
        self.assertEqual(pending["outcome"], "prepare")
        self.assertEqual(pending["events"][0]["next_step"], event["next_step"])
        # 有后续行动建议不等于尚未达到提醒条件。是否符合委托由模型按当轮证据判断。
        notice = candidate(dict(action="notify", reason="已满足当前条件", events=[event]))
        self.assertEqual(notice["outcome"], "notify")
        for data in (notice, pending):
            self.assertEqual(data["events"][0]["evidence"][0]["quote"], EVENT["evidence"][0]["quote"])

    def test_reject_invalid_or_truncated_candidates_without_echoing_them(self):
        raw = json.dumps(NOTICE)
        for invalid in (raw[:-1], "推理过程" + raw, raw + raw,
                        '{"action":"notify","action":"quiet","reason":"无","events":[]}'):
            result = decide(invalid, [SOURCE])
            self.assertEqual(result["outcome"], "incomplete")
            self.assertEqual(result["events"], [])
            self.assertNotIn("推理过程", result["reason"])
        for patch_data in ({"action": "superseded"}, {"action": "quiet"}, {"events": []},
                           {"reason": " "}, {"reason": "a\0b"}, {"reason": "a" * 401}, {"tool": "send"},
                           {"events": [{**EVENT, "next_step": 1}]}, {"events": [{**EVENT, "url": "x"}]},
                           {"events": [{**EVENT, "evidence": []}]}):
            self.assertEqual(candidate({**NOTICE, **patch_data})["outcome"], "incomplete")

    def test_quiet_omission_and_only_complete_json_fences(self):
        for data in (dict(action="quiet", reason="没有变动"), NOTICE):
            raw = json.dumps(data)
            for text in (raw, f"```json\n{raw}\n```", f" ```\r\n{raw}\r\n``` "):
                result, issue = evaluate_candidate(text, [SOURCE])
                self.assertIsNone(issue)
                self.assertEqual(result["outcome"], data["action"])
                self.assertEqual(result["events"], data.get("events", []))
            for invalid in (f"说明：\n```json\n{raw}\n```", f"```json\n{raw}\n```\n{raw}", f"```json\n{raw}"):
                self.assertEqual(decide(invalid, [SOURCE])["outcome"], "incomplete")

    def test_repair_is_limited_to_fixed_instructions(self):
        for event, expected in (({**EVENT, "next_step": None}, "format"), ({**EVENT, "evidence": []}, "evidence"),
                                ({**EVENT, "evidence": [dict(label="T2", quote="缺少根据")]}, "evidence"),
                                ({**EVENT, "version": "8.1"}, "version")):
            raw = json.dumps({**NOTICE, "events": [event]})
            result, issue = evaluate_candidate(raw, [SOURCE])
            self.assertEqual(result["outcome"], "incomplete")
            self.assertEqual(issue, expected)
            self.assertNotIn(EVENT["fact"], repair_instruction(issue))
        misplaced = json.dumps({**NOTICE, "next_step": "附加建议"})
        self.assertEqual(evaluate_candidate(misplaced, [SOURCE])[1], "format")
        self.assertEqual(evaluate_candidate(json.dumps(NOTICE)[:-1], [SOURCE])[1], "format")

    def test_unsafe_candidates_never_request_repair(self):
        raw = json.dumps(NOTICE)
        cases = [raw + raw, raw.replace('"quote":', '"quote":"另一条","quote":'),
                 json.dumps({**NOTICE, "actions": ["send"]}),
                 json.dumps({**NOTICE, "reason": "Authorization: Bearer private-example"}),
                 json.dumps({**NOTICE, "next_step": {"tool": "send"}}),
                 json.dumps({**NOTICE, "events": [{**EVENT, "secret": "private-example"}]})]
        for item in cases:
            decision, issue = evaluate_candidate(item, [SOURCE])
            self.assertEqual(decision["outcome"], "incomplete")
            self.assertIsNone(issue)
            self.assertNotIn("private-example", str(decision))
        for sources in ([], [SOURCE, SOURCE]):
            self.assertEqual(evaluate_candidate(raw, sources)[1], None)

    def test_merge_by_fact_not_url_or_model_title(self):
        copy = {**EVENT, "subject": " ａ ", "version": "v2.0",
                "evidence": [dict(label="T2", quote="中文表格离线识别")]}
        events = _merge([EVENT, copy], [])
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0]["evidence"]), 2)
        self.assertEqual(len(EVENT["evidence"]), 1)
        shown = [SimpleNamespace(events=[EVENT])]
        self.assertEqual(_merge([copy], shown), [])
        revised = {**EVENT, "subject": "A v2.0", "fact": "新增 离线识别。", "condition": "断 网环境！"}
        self.assertEqual(_merge([revised], shown), [])
        counts = [{**EVENT, "fact": f"新增 {value} 项"} for value in ("12 3", "123")]
        self.assertEqual(_merge(counts, []), counts)
        for fields in (dict(subject="B"), dict(version="2.1"), dict(condition="仅联网环境"),
                       dict(fact="新增离线识别失败"), dict(fact="旧版支持离线识别")):
            changed = {**EVENT, **fields}
            self.assertEqual(_merge([changed], shown), [changed])

    def test_version_whitespace_and_release_boundaries(self):
        def synth(version, source):
            quote = f"S {source} 增加双声道。"
            event = {**EVENT, "subject": "合成器 S", "version": version, "fact": "增加双声道", "condition": "录音",
                     "evidence": [dict(label="T1", quote=quote)]}
            return candidate({**NOTICE, "events": [event]}, [{**SOURCE, "text": quote}])

        first = synth("7.4 正式版", "7.4 正式版")
        self.assertEqual(first["outcome"], "notify")
        other = synth("v7.4  正式版", "7.4\t正式版")
        self.assertEqual(other["outcome"], "notify")
        self.assertEqual(_merge(other["events"], [SimpleNamespace(events=first["events"])]), [])
        self.assertEqual(synth("7.4-beta2 测试版", "7.4-beta2　测试版")["outcome"], "notify")
        for version, source in (("1.2", "11.20"), ("1.2", "1.2-beta"), ("1.2-beta", "1.2-beta2"),
                                ("12 3", "123"), ("123", "12 3"), ("v2", "图 2"), ("12.1", "12.1.0")):
            with self.subTest(version=version, source=source):
                self.assertEqual(synth(version, source)["outcome"], "incomplete")

    def test_version_must_belong_to_the_quoted_change_at_generation_and_settlement(self):
        from app.services.followup_decision import validated

        quote = "新增中文表格离线识别"
        for separator in ("。", "；", "; ", ". ", "\n", "，", ", "):
            text = f"A v2.0 {quote}{separator}A v2.1 只调整菜单。"
            sources = [{**SOURCE, "text": text}]
            with self.subTest(separator=separator):
                self.assertEqual(candidate(NOTICE, sources)["outcome"], "notify")
                bad = {**EVENT, "version": "2.1"}
                for refs in (bad["evidence"], [*bad["evidence"], dict(label="T1", quote="v2.1 只调整菜单")]):
                    raw = {**NOTICE, "events": [{**bad, "evidence": refs}]}
                    self.assertEqual(evaluate_candidate(json.dumps(raw), sources)[1], "version")
                    self.assertEqual(validated(raw, sources)["outcome"], "incomplete")
                mixed = candidate({**NOTICE, "events": [EVENT, bad]}, sources)
                self.assertEqual(mixed["events"], [EVENT])
                self.assertNotEqual(mixed["reason"], NOTICE["reason"])

    def test_ambiguous_repeated_quote_and_unrelated_source_do_not_prove_version(self):
        quote = EVENT["evidence"][0]["quote"]
        text = f"A v2.0 {quote}。A v2.1 {quote}。"
        self.assertEqual(candidate(NOTICE, [{**SOURCE, "text": text}])["outcome"], "incomplete")
        event = {**EVENT, "evidence": [dict(label="T1", quote=f"v2.0 {quote}。")]}
        self.assertEqual(candidate({**NOTICE, "events": [event]}, [{**SOURCE, "text": text}])["outcome"], "notify")
        adjacent = f"A v2.1 发布。{quote}。A v2.0 只调整菜单。"
        refs = [dict(label="T1", quote=quote), dict(label="T1", quote="A v2.0 只调整菜单")]
        result = candidate({**NOTICE, "events": [{**EVENT, "evidence": refs}]}, [{**SOURCE, "text": adjacent}])
        self.assertEqual(result["outcome"], "incomplete")
        bare = f"2.0 只调整菜单。2.1 {quote}。"
        self.assertEqual(candidate(NOTICE, [{**SOURCE, "text": bare}])["outcome"], "incomplete")
        sources = [{**SOURCE, "text": f"A v2.0-beta {quote}。"}, dict(label="T2", text="v2.0 发布。")]
        event["evidence"] = [dict(label="T1", quote="v2.0"), dict(label="T2", quote="v2.0 发布")]
        self.assertEqual(candidate({**NOTICE, "events": [event]}, sources)["outcome"], "incomplete")

    def test_multiline_version_measurements_and_independent_evidence(self):
        quote = "A v2.0 发布。\n识别耗时 1.5 秒，误差 3.5%。"
        sources = [{**SOURCE, "text": quote}, dict(label="T2", text="实验环境已断网。")]
        refs = [dict(label="T1", quote=quote), dict(label="T2", quote="实验环境已断网")]
        event = {**EVENT, "evidence": refs}
        self.assertEqual(candidate({**NOTICE, "events": [event]}, sources)["outcome"], "notify")
        self.assertEqual(candidate({**NOTICE, "events": [{**event, "evidence": refs[1:]}]}, sources)["outcome"],
                         "incomplete")

    def test_shared_quote_does_not_merge_distinct_changes(self):
        quote = "车站 N 1.2 增设无障碍出口，取消夜间出口。"
        opening = {**EVENT, "subject": "车站 N", "version": "1.2", "fact": "增设无障碍出口", "condition": "乘客",
                   "evidence": [dict(label="T1", quote=quote)]}
        closing = {**opening, "fact": "取消夜间出口"}
        shown = [SimpleNamespace(events=[opening])]
        self.assertEqual(_merge([opening, closing], shown), [closing])
        self.assertEqual(_merge([opening, closing], []), [opening, closing])

    def test_mixed_unverified_events_do_not_pollute_verified_advice(self):
        for fields in (dict(version="3.1"), dict(evidence=[dict(label="T1", quote="错误原文")])):
            bad = {**EVENT, "subject": "错误对象", **fields}
            data = {**NOTICE, "events": [bad, EVENT], "reason": "错误对象有变化"}
            result, issue = evaluate_candidate(json.dumps(data), [SOURCE])
            self.assertIsNone(issue)
            self.assertEqual(result["outcome"], "notify")
            self.assertEqual(result["events"], [EVENT])
            self.assertNotIn("错误对象", result["reason"])


class SettlementTests(schedules.Fixture):
    database = schedules.ScheduleTests.database

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP="1"))
        with self.sessions.begin() as db:
            file = db.get(ProjectFile, "selected")
            file.parsed_text = TEXT
            revision = ensure_current_revision(db=db, project_file=file)
            self.sources = [{**SOURCE, "revision_id": revision.id, "title": file.file_name}]
        self.task_id = self.confirm(project_id="p", delivery="followup", file_ids=["selected"],
                                    followup_spec=dict(criteria="仅提醒离线能力"))["id"]

    def enqueue(self):
        response = self.manual(str(uuid4()))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["run_id"]

    def finish(self, db, run_id, data=NOTICE):
        run = db.get(ChatRun, run_id)
        run.status = "running"
        summary = settle(db, run, {**candidate(data, self.sources), "sources": self.sources})
        # 单独测试 settle，补齐通常由 ChatRunService._terminal 写入的消息终态，允许下一轮入队。
        run.status = "succeeded"
        db.get(Message, run.assistant_message_id).status = "done"
        self.assertNotIn(EVENT["fact"], summary)
        return db.get(FollowupCheck, run_id)

    def test_repeat_and_same_transaction_rollback(self):
        first = self.enqueue()
        with self.sessions() as db:
            check = self.finish(db, first)
            self.assertEqual(check.outcome, "notify")
            self.assertNotIn("text", check.sources[0])
            self.assertEqual(db.get(FollowupState, self.task_id).last_success_run_id, first)
            db.rollback()
            self.assertIsNone(db.get(FollowupCheck, first).outcome)
            self.assertIsNone(db.get(FollowupState, self.task_id).last_success_run_id)
            self.finish(db, first)
            self.assertEqual(self.finish(db, first, dict(action="quiet", reason="旧响应", events=[])).outcome, "notify")
            db.commit()
        second = self.enqueue()
        with self.sessions.begin() as db:
            self.assertEqual(self.finish(db, second).outcome, "quiet")

    def test_handled_context_retained_until_criteria_change(self):
        run_id = self.enqueue()
        with self.sessions.begin() as db:
            check = self.finish(db, run_id)
            task, state = db.get(PersonalTask, self.task_id), db.get(FollowupState, self.task_id)
            check.handled = True
            state.version += 1
            db.flush()
            history = recent_context(db, task, state)[0]
            self.assertIn("已提醒且已处理 A 版本 2.0", history)
            self.assertIn(EVENT["evidence"][0]["quote"], history)
            self.assertIn(EVENT["condition"], history)
            state.review_from_version = state.version
            self.assertEqual(recent_context(db, task, state), [])

    def test_mixed_events_do_not_repeat_old_reason(self):
        first = self.enqueue()
        with self.sessions.begin() as db:
            self.finish(db, first)
        second = self.enqueue()
        other = {**EVENT, "subject": "内部样例", "fact": "没有实测", "condition": "本地测试",
                 "evidence": [dict(label="T1", quote="尚未进行本地测试")]}
        with self.sessions.begin() as db:
            check = self.finish(db, second, {**NOTICE, "events": [EVENT, other]})
            self.assertEqual(check.outcome, "notify")
            self.assertEqual(check.events, [other])
            self.assertNotIn(NOTICE["reason"], check.reason)

    def test_superseded_after_pausing_and_resuming(self):
        run_id = self.enqueue()
        for action in ("pause", "resume"):
            self.assertEqual(self.client.post(self.path + "/" + action).status_code, 200)
        with self.sessions.begin() as db:
            check = self.finish(db, run_id)
            self.assertEqual(check.outcome, "superseded")
            self.assertEqual(check.events, [])
            self.assertIsNone(db.get(FollowupState, self.task_id).last_success_run_id)

    def test_changed_or_revoked_source_cannot_publish_or_enter_history(self):
        first = self.enqueue()
        with self.sessions.begin() as db:
            self.finish(db, first, {**NOTICE, "action": "prepare"})
        second = self.enqueue()
        with self.sessions.begin() as db:
            task, state = db.get(PersonalTask, self.task_id), db.get(FollowupState, self.task_id)
            self.assertIn(EVENT["next_step"], recent_context(db, task, state)[0])
            file = db.get(ProjectFile, "selected")
            file.parsed_text += "修订后内容"
            db.flush()
            self.assertEqual(self.finish(db, second).outcome, "superseded")
            self.assertEqual(state.last_success_run_id, first)
            file.user_id = "other"
            db.flush()
            self.assertEqual(recent_context(db, task, state), [])

    def test_missing_old_revision_cannot_suppress_new_evidence(self):
        first = self.enqueue()
        with self.sessions.begin() as db:
            self.finish(db, first).handled = True
            file = db.get(ProjectFile, "selected")
            file.parsed_text += "最新修订"
            revision = ensure_current_revision(db=db, project_file=file)
            db.delete(db.get(FileRevision, self.sources[0]["revision_id"]))
            self.sources = [{**self.sources[0], "revision_id": revision.id, "text": file.parsed_text}]
        second = self.enqueue()
        with self.sessions.begin() as db:
            check = self.finish(db, second)
            self.assertEqual(check.outcome, "notify")
            self.assertEqual(check.sources[0]["revision_id"], revision.id)

    def test_visible_history_beyond_hidden_batch(self):
        # 前四项仍可查。最后三项的旧来源已失效，其中一项与更早的已处理提醒相同。
        records = []
        for i in range(7):
            rid = self.enqueue()
            with self.sessions.begin() as db:
                check = self.finish(db, rid, {**NOTICE, "events": [dict(EVENT, subject=f"对象{i}")]})
                check.created_at = schedules.STAMP + timedelta(seconds=i)
                check.handled = i == 1
                records.append(rid)
        with self.sessions.begin() as db:
            for rid in records[4:]:
                check = db.get(FollowupCheck, rid)
                check.sources = [dict(check.sources[0], revision_id="missing")]
            db.get(FollowupCheck, records[6]).events = db.get(FollowupCheck, records[1]).events

        with patch("app.services.followup_service._HISTORY_BATCH", 3):
            with self.sessions() as db:
                task, state = db.get(PersonalTask, self.task_id), db.get(FollowupState, self.task_id)
                history = recent_context(db, task, state)
                self.assertEqual(len(history), 3)
                for i, summary in enumerate(history, 1):
                    self.assertIn(f"对象{i}", summary)
                self.assertIn("已提醒且已处理", history[0])

            rid = self.enqueue()
            hidden, handled = (dict(EVENT, subject=f"对象{i}") for i in (4, 1))
            with self.sessions.begin() as db, patch("app.services.followup_context.historical_sources",
                                                   wraps=historical_sources) as verify:
                check = self.finish(db, rid, {**NOTICE, "events": [handled, hidden]})
                self.assertEqual(check.events, [hidden])
                batches = [{row.run_id for row in call.args[2]} for call in verify.call_args_list]
                self.assertEqual(batches, [{records[4], records[6]}, {records[1]}])

    def test_does_not_expose_unrelated_pending_question_or_more_than_three_rounds(self):
        for i in range(4):
            run_id = self.enqueue()
            with self.sessions.begin() as db:
                self.finish(db, run_id, {**NOTICE, "action": "prepare", "reason": str(i) * 390})
        with self.sessions.begin() as db:
            task, state = db.get(PersonalTask, self.task_id), db.get(FollowupState, self.task_id)
            state.pending_question = "未经来源复核的问题"
            history = recent_context(db, task, state)
            self.assertEqual(len(history), 3)
            self.assertTrue(all(len(item) <= 400 for item in history))
            self.assertNotIn(state.pending_question, "".join(history))

    def test_missing_evidence_does_not_advance_last_check(self):
        run_id = self.enqueue()
        with self.sessions.begin() as db:
            self.assertEqual(self.finish(db, run_id, {**NOTICE, "events": []}).outcome, "incomplete")
            self.assertIsNone(db.get(FollowupState, self.task_id).last_success_run_id)


class MethodHistoryTests(MethodFixture):
    database = schedules.ScheduleTests.database

    def test_disabled_method_still_deduplicates_until_revoked(self):
        release = self.enable()["release_id"]
        self.issue("3.0")
        self.apply("disable", release_id=release)
        duplicate = self.issue("3.0")
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, duplicate).outcome, "quiet")
        self.apply("revoke", release_id=release, affected_task_ids=[])
        self.issue("3.1")
        fresh = self.issue("3.0")
        with self.sessions() as db:
            self.assertEqual(db.get(FollowupCheck, fresh).outcome, "notify")
