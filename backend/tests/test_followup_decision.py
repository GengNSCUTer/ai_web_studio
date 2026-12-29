"""跟进候选、证据、去重与事务内交付的定向测试。"""

from copy import deepcopy
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.models.chat_run import ChatRun
from app.models.message import Message
from app.models.personal import FollowupCheck, FollowupState, PersonalTask
from app.models.project_file import ProjectFile
from app.services.followup_decision import decide
from app.services.followup_service import _merge, recent_context, settle
from app.services.workspace_file_provenance import ensure_current_revision
from backend.tests import test_workspace_schedules as schedules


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

    def test_reject_invalid_or_truncated_candidates_without_echoing_them(self):
        raw = json.dumps(NOTICE)
        for invalid in (raw[:-1], "推理过程" + raw, raw + raw, "```json\n" + raw + "\n```",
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

    def test_merge_by_fact_not_url_or_model_title(self):
        source2 = {**SOURCE, "label": "T2", "url": "https://example.invalid/story"}
        copy = {**EVENT, "subject": " ａ ", "version": "v2.0",
                "evidence": [dict(label="T2", quote="中文表格离线识别")]}
        events, uncertain = _merge([deepcopy(EVENT), copy], [], [SOURCE, source2])
        self.assertFalse(uncertain)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0]["evidence"]), 2)
        shown = [SimpleNamespace(events=[EVENT])]
        self.assertEqual(_merge([copy], shown, [source2]), ([], False))
        new = {**EVENT, "version": "2.1"}
        self.assertTrue(_merge([new], shown, [SOURCE])[1])
        self.assertTrue(_merge([new], shown, [{**SOURCE, "text": TEXT.replace("2.0", "12.10")}])[1])
        self.assertEqual(_merge([new], shown, [{**SOURCE, "text": TEXT.replace("2.0", "2.1")}]), ([new], False))
        changed = {**EVENT, "fact": "复测失败", "condition": "扫描件",
                   "evidence": [dict(label="T1", quote="扫描件识别失败")]}
        self.assertEqual(_merge([changed], shown, [{**SOURCE, "text": TEXT + "扫描件识别失败"}]), ([changed], False))
        self.assertTrue(_merge([{**EVENT, "subject": "解析器 A"}], shown, [SOURCE])[1])

    def test_version_whitespace_and_release_boundaries(self):
        def synth(version, source, *, shown=(), subject="合成器 S", fact="增加双声道"):
            quote = f"S {source} 增加双声道。"
            event = {**EVENT, "subject": subject, "version": version, "fact": fact, "condition": "录音",
                     "evidence": [dict(label="T1", quote=quote)]}
            return _merge([event], shown, [{**SOURCE, "text": quote}], criteria="每个版本只提醒一次。")

        events, uncertain = synth("7.4 正式版", "7.4 正式版")
        self.assertFalse(uncertain)
        shown = [SimpleNamespace(events=events)]
        self.assertEqual(synth("v7.4  正式版", "7.4\t正式版", shown=shown,
                               subject="合成器 S v7.4　正式版", fact="支持立体声"), ([], False))
        self.assertFalse(synth("7.4-beta2 测试版", "7.4-beta2　测试版")[1])
        for version, source in (("1.2", "11.20"), ("1.2", "1.2-beta"), ("1.2-beta", "1.2-beta2"),
                                ("12 3", "123"), ("123", "12 3")):
            with self.subTest(version=version, source=source):
                self.assertTrue(synth(version, source)[1])

    def test_once_per_release_needs_explicit_criteria_and_the_same_cited_product(self):
        def navigation(subject, quote, **fields):
            return {**EVENT, "subject": subject, "version": "1.2", "fact": "新增室内导航", "condition": "商场",
                    "evidence": [dict(label="T1", quote=quote)], **fields}

        first = navigation("地图 N", "N 1.2 稳定版支持室内导航。")
        shown = [SimpleNamespace(events=[first])]
        once = "只看导航。每个版本只提醒一次。"

        def review(item, criteria=once):
            return _merge([item], shown, [{**SOURCE, "text": item["evidence"][0]["quote"]}], criteria=criteria)

        repost = navigation("地图 N v1.2 稳定版", "周刊 · 转载 N 1.2 稳定版支持室内导航。仅限商场。",
                            fact="商场中也能指路", condition="购物中心")
        self.assertEqual(review(repost), ([], False))
        self.assertEqual(review(repost, "看导航，同一版本不重复提醒。"), ([], False))
        self.assertEqual(review(repost, ""), ([repost], True))
        update = navigation("地图 N", "N 1.2 复测时楼层识别失败。", fact="楼层识别失败", condition="车站")
        for criteria in ("", "并非每个版本只提醒一次。", "每个版本只提醒一次，重大故障除外。"):
            self.assertEqual(review(update, criteria), ([update], False))
        other = navigation("地图 M", "M 1.2 附带车站地图。", fact="附带车站地图", condition="车站")
        self.assertEqual(review(other), ([other], False))
        for version in ("11.20", "1.2-beta1", "1.2.1"):
            changed = navigation("地图 N", f"N {version} 提供楼层图。", version=version)
            self.assertEqual(review(changed), ([changed], False))
            self.assertTrue(review({**update, "evidence": changed["evidence"]})[1])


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
            self.assertIn("已提醒且已处理 A 版本 2.0", recent_context(db, task, state)[0])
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
