"""真实 PostgreSQL 计划、租约、Worker 和事件，仅替换流式模型。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import select

from backend.tests import test_workspace_schedules as schedules
from backend.tests.test_followup import FOLLOWUP
from app.core.config import settings
from app.models.agent_runtime import AgentApproval, AgentRun, FileRevision
from app.models.chat_run import ChatRun, ChatRunEvent, ChatRunMemoryTrigger
from app.models.message import Message
from app.models.observability import ChatRuntimeMetric
from app.models.personal import FollowupCheck, FollowupState, PersonalTask
from app.models.project_file import ProjectFile
from app.models.tool_config import WorkspaceToolSetting
from app.services import followup_inbox, schedule_service
from app.services.chat_provider_service import ChatStreamEvent, bounded_requests
from app.services.chat_run_service import ChatRunService
from app.services.chat_run_worker import ChatRunWorker
from app.services.runtime_lease import utcnow


def notify(quote='body-selected'):
    return dict(action='notify', reason='内部候选', events=[
        dict(subject='解析器', fact='新增中文表格', condition='离线', impact='旧阻碍有望消失',
             next_step='复测旧样例', evidence=[dict(label='T1', quote=quote)])])


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需要隔离 PostgreSQL')
class FollowupWorkerTests(schedules.Fixture):
    database = schedules.PostgresScheduleTests.database

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, AIWS_PERSONAL_FOLLOWUP='1'))
        self.key = self.confirm(**FOLLOWUP)['id']
        self.prompts = []

    def enqueue(self, key='manual'):
        response = self.manual(key)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['run_id']

    def worker(self, *, answer=None, observe=None, finish='stop', responses=None, usage=None):
        scripted = iter(responses) if responses is not None else None
        counts = iter(usage) if usage is not None else None
        async def generate(**options):
            self.assertTrue(options["json_mode"])
            self.assertTrue(bounded_requests.get())
            self.prompts.append(options['messages'])
            yield ChatStreamEvent('reasoning_delta', '私密推理')
            value = next(scripted) if scripted else answer or notify()
            raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            yield ChatStreamEvent('answer_delta', raw[:8])
            if observe:
                await observe()
            yield ChatStreamEvent('answer_delta', raw[8:])
            totals = next(counts) if counts else dict(input_tokens=77, output_tokens=32, other='私密字段')
            if totals:
                yield ChatStreamEvent('provider_usage', data=totals)
            if finish:
                yield ChatStreamEvent('provider_finish', data=dict(finish_reason=finish))

        return ChatRunWorker(session_factory=self.sessions,
                             provider_factory=lambda: SimpleNamespace(stream_chat_events=generate))

    def execute(self, **options):
        self.assertTrue(asyncio.run(self.worker(**options).run_once('background')))

    def verify(self, rid, outcome, *, status='succeeded'):
        with self.sessions() as db:
            chat = db.get(ChatRun, rid)
            check = db.get(FollowupCheck, rid)
            self.assertEqual(chat.status, status, chat.error_code)
            self.assertEqual(check.outcome, outcome)
            message = db.get(Message, chat.assistant_message_id)
            self.assertEqual(chat.content, message.content)
            self.assertFalse(chat.reasoning_content or message.reasoning_content)
            events = list(db.scalars(select(ChatRunEvent.event_json).filter_by(run_id=rid)))
            metric = db.scalar(select(ChatRuntimeMetric).filter_by(assistant_message_id=message.id))
            public = str([ChatRunService.snapshot(chat), events, metric.stats_json if metric else None])
            for text in ('内部候选', '私密推理', '私密字段', 'body-selected', 'action', 'quote'):
                self.assertNotIn(text, public)
            answers = [e['text'] for e in map(json.loads, events) if e['type'] == 'answer_delta']
            self.assertEqual(answers, [chat.content] if status == 'succeeded' else [])
            self.assertFalse(db.get(ChatRunMemoryTrigger, rid))
            self.assertFalse(db.scalar(select(AgentRun.id)))
            self.assertFalse(db.scalar(select(AgentApproval.id)))
            self.assertFalse(json.loads(chat.public_progress_json or '{}').get('artifact_ids'))
            if outcome != 'notify':
                self.assertFalse(check.events)
            return chat, check

    def stats(self, chat):
        with self.sessions() as db:
            metric = db.scalar(select(ChatRuntimeMetric).filter_by(assistant_message_id=chat.assistant_message_id))
            return json.loads(metric.stats_json)

    def test_only_invalid_candidate_gets_one_private_repair_and_combined_usage(self):
        rid = self.enqueue()
        self.execute(responses=['{"reason":"内部候选"', notify()])
        chat, _ = self.verify(rid, 'notify')
        stats = self.stats(chat)
        self.assertEqual((chat.model_attempts, stats['followup_requests']), (2, 2))
        self.assertEqual((stats['followup_issue'], stats['followup_repair']), ('format', 'repaired'))
        self.assertEqual(json.loads(chat.public_progress_json)['usage'],
                         dict(input_tokens=154, output_tokens=64, estimated=False))
        first, repaired = self.prompts
        self.assertEqual(repaired[1:], first[1:])
        self.assertTrue(repaired[0]['content'].startswith(first[0]['content'] + '\n'))
        self.assertNotIn('内部候选', str(repaired))
        with self.sessions() as db:
            events = list(db.scalars(select(ChatRunEvent.event_json).filter_by(run_id=rid)))
        self.assertNotIn('generation_restarted', str(events))

    def test_bad_reference_cannot_loop_or_turn_missing_usage_into_zero(self):
        rid = self.enqueue()
        unknown = notify()
        unknown['events'][0]['evidence'][0]['label'] = 'T9'
        self.execute(responses=[notify('私密字段'), unknown], usage=[dict(input_tokens=32, output_tokens=9), None])
        chat, _ = self.verify(rid, 'incomplete')
        stats = self.stats(chat)
        self.assertEqual((len(self.prompts), chat.model_attempts, stats['followup_requests']), (2, 2, 2))
        self.assertNotIn('私密字段', str(self.prompts[1]))
        self.assertEqual((stats['followup_issue'], stats['followup_repair']), ('evidence', 'unresolved'))
        self.assertNotIn('provider_input_tokens', stats)
        self.assertNotIn('provider_output_tokens', stats)
        self.assertTrue(json.loads(chat.public_progress_json)['usage']['estimated'])

    def test_operation_or_secret_cannot_prompt_repair(self):
        for key, candidate in [('operation', dict(notify(), actions=['write'])),
                               ('secret', dict(notify(), reason='authorization: example'))]:
            rid = self.enqueue(key)
            self.execute(answer=candidate)
            chat, _ = self.verify(rid, 'incomplete')
            self.assertEqual(chat.model_attempts, 1)
            self.assertNotIn('followup_repair', self.stats(chat))

    def test_repair_budget_and_disabled_switch_are_checked_again(self):
        from app.services.context_governance_service import ContextBudgetExceeded, ContextGovernanceService
        rid = self.enqueue()
        with patch.object(ContextGovernanceService, 'require_fit', side_effect=[(24, 12), ContextBudgetExceeded]):
            self.execute(answer='{')
        chat, _ = self.verify(rid, 'incomplete')
        self.assertEqual((chat.model_attempts, self.stats(chat)['followup_repair']), (1, 'skipped_budget'))

        async def disable():
            os.environ['AIWS_PERSONAL_FOLLOWUP'] = '0'

        second = self.enqueue('disabled')
        self.execute(answer='{', observe=disable)
        chat, _ = self.verify(second, 'superseded')
        self.assertEqual((chat.model_attempts, self.stats(chat)['followup_repair']), (1, 'skipped_stale'))
        self.assertEqual(len(self.prompts), 2)

    def test_recovery_shares_the_repair_limit(self):
        rid = self.enqueue()
        with self.sessions() as db:
            service = ChatRunService(db)
            claim = service.claim_next('first', 'background')
            self.assertTrue(service.start_generation(claim))
            self.assertTrue(service.interrupt(claim))
        self.execute(answer='{')
        chat, _ = self.verify(rid, 'incomplete')
        self.assertEqual((chat.model_attempts, len(self.prompts)), (2, 1))
        self.assertEqual(self.stats(chat)['followup_repair'], 'skipped_limit')

    def test_user_facing_reason_precedes_action_in_examples_and_works_in_either_order(self):
        for index, keys in enumerate((("reason", "action", "events"), ("action", "reason", "events"))):
            with self.sessions.begin() as db:
                db.get(ProjectFile, 'selected').parsed_text = f'观察记录 {index}'
            rid = self.enqueue(f'order{index}')
            data = dict(reason="没有新变化", action="quiet", events=[])
            self.execute(answer={key: data[key] for key in keys})
            chat, _ = self.verify(rid, 'quiet')
            self.assertEqual(chat.model_attempts, 1)
        system, user = self.prompts[-1]
        self.assertEqual((system["role"], user["role"]), ("system", "user"))
        self.assertNotIn("method", json.loads(user["content"]))
        prompt = system["content"]
        decoder = json.JSONDecoder()
        actions = []
        for offset, char in enumerate(prompt):
            if char != "{":
                continue
            try:
                data, _ = decoder.raw_decode(prompt, offset)
            except json.JSONDecodeError:
                continue
            if not {"action", "reason"} <= data.keys():
                continue
            self.assertEqual(list(data), ["reason", "action", "events"])
            actions.append(data["action"])
        self.assertIn("quiet", actions)
        self.assertIn("notify", actions)

    @patch.dict(os.environ, AIWS_SCHEDULE_GRACE_MINUTES='15')
    def test_daily_outage_replay_verifies_settlement_inbox_and_revocation(self):
        # 模拟服务停机三天。合并后的最近时槽恰好在宽限内，两个调度器同时恢复。
        self.key = self.confirm(**FOLLOWUP, idempotency_key='daily', schedule='daily', at='10:30')['id']
        first = schedules.STAMP + timedelta(days=3)
        def tick(stamp):
            with patch.object(schedule_service, 'now', return_value=stamp):
                return self.tick()

        def inbox():
            with self.sessions() as db:
                return [item['run_id'] for item in followup_inbox.page(db, 'owner', 'p', None, 20)['items']]

        def settle(stamp, outcome, **options):
            with self.sessions() as db:
                rid = db.scalars(select(ChatRun.id).filter_by(schedule_id=self.key, scheduled_at=stamp)).one()
            self.execute(**options)
            self.verify(rid, outcome)
            return rid

        with patch.object(schedule_service, 'now', return_value=first + timedelta(minutes=10)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(lambda _: self.tick(), range(2))), [0, 1])
        notice = settle(first, 'notify')
        self.assertEqual(inbox(), [notice])
        # 游标回退也不能重建已结算的检查或卡片。
        with self.sessions.begin() as db:
            db.get(PersonalTask, self.key).next_run_at = first
        self.assertEqual(tick(first), 0)
        self.assertEqual(inbox(), [notice])
        second = first + timedelta(days=1)
        self.assertEqual(tick(second), 1)
        settle(second, 'quiet')
        self.assertEqual(inbox(), [notice])
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(tick(second + timedelta(days=1, hours=1)), 0)
        with self.sessions.begin() as db:
            self.assertIn('跳过', db.get(PersonalTask, self.key).progress)
            db.get(ProjectFile, 'selected').parsed_text += '新修订'

        async def revoke():
            with self.sessions.begin() as db:
                db.add(WorkspaceToolSetting(project_id='p', tool_key='workspace.files.read', is_enabled=False))

        fourth = second + timedelta(days=2)
        self.assertEqual(tick(fourth), 1)
        settle(fourth, 'superseded', observe=revoke)
        self.assertEqual(inbox(), [])
        self.assertEqual(tick(fourth + timedelta(days=1)), 0)
        with self.sessions() as db:
            self.assertEqual(db.get(PersonalTask, self.key).status, 'paused')
            self.assertEqual(len(db.scalars(select(FollowupCheck)).all()), 3)
            self.assertEqual(len(db.scalars(select(ChatRun)).all()), 3)
            self.assertIsNone(db.scalar(select(AgentApproval)))

    def test_duplicate_trigger_and_events_private_until_settlement(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, retry = pool.map(self.enqueue, ('same', 'same'))
        self.assertEqual(first, retry)
        self.assertEqual(self.manual('overlap').status_code, 409)
        self.execute()
        chat, check = self.verify(first, 'notify')
        self.assertEqual(chat.model_attempts, 1)
        self.assertEqual(json.loads(chat.public_progress_json)['usage']['output_tokens'], 32)
        self.assertNotIn('text', check.sources[0])
        with self.sessions() as db:
            file = db.get(ProjectFile, 'selected')
            self.assertEqual(file.parsed_text, 'body-selected')
            revision = db.get(FileRevision, check.sources[0]['revision_id'])
            self.assertEqual((revision.project_file_id, revision.created_by), (file.id, 'baseline'))
            self.assertEqual(db.get(FollowupState, self.key).last_success_run_id, first)
        payload = json.loads(self.prompts[0][1]['content'])
        self.assertEqual(payload['criteria'], FOLLOWUP['followup_spec']['criteria'])
        self.assertEqual(payload['prior_decision'], FOLLOWUP['followup_spec']['prior_decision'])
        self.assertEqual(payload['recent'], [])
        self.assertEqual(payload['sources'], [dict(label='T1', title='selected.txt', text='body-selected')])
        self.assertNotIn('body-unselected', str(self.prompts))
        from app.services.followup_service import UNCHANGED_REASON
        with patch('app.services.followup_context.gather_research') as planner:
            for i in range(4):
                second = self.enqueue(f'repeat{i}')
                self.execute()
                skipped, check = self.verify(second, 'quiet')
                self.assertEqual((skipped.model_attempts, check.reason), (0, UNCHANGED_REASON))
            planner.assert_not_called()
        self.assertEqual(len(self.prompts), 1)
        with self.sessions.begin() as db:
            db.get(ProjectFile, 'selected').parsed_text += '更新说明'
        changed = self.enqueue('changed')
        self.execute()
        self.verify(changed, 'quiet')
        recent = json.loads(self.prompts[1][1]['content'])['recent']
        self.assertEqual(len(recent), 1)
        self.assertIn('新增中文表格', recent[0])

    def test_followup_lifecycle_only_reports_started_requests(self):
        from app.services.agent_plugins import AgentPlugin
        from backend.tests.test_agent_plugins import installed

        seen = []
        with installed(AgentPlugin("sample", "1", seen.append)):
            rid = self.enqueue()
            self.execute()
            self.verify(rid, "notify")
            self.assertEqual([event.stage for event in seen if event.stage.startswith("followup_request")],
                             ["followup_request", "followup_request_finish"])
            self.assertNotIn("body-selected", str(seen))
            self.assertEqual(seen[-1].status, "completed")
            seen.clear()
            with self.sessions.begin() as db:
                db.get(ProjectFile, "selected").parsed_text = " "
            empty = self.enqueue("empty")
            self.execute()
            self.verify(empty, "incomplete")
            self.assertFalse(any("request" in event.stage for event in seen))
            self.assertEqual(seen[-1].status, "completed")

    def test_incomplete_and_stale_inputs_skip_model(self):
        with self.sessions.begin() as db:
            db.get(ProjectFile, 'selected').parsed_text = ' '
        empty = self.enqueue()
        self.execute()
        chat, _ = self.verify(empty, 'incomplete')
        self.assertEqual(chat.model_attempts, 0)
        with self.sessions.begin() as db:
            db.get(ProjectFile, 'selected').parsed_text = 'body-selected'
        old = self.enqueue('stale')
        for action in ('pause', 'resume'):
            self.assertEqual(self.client.post(self.path + '/' + action).status_code, 200)
        self.execute()
        chat, _ = self.verify(old, 'superseded')
        self.assertEqual(chat.model_attempts, 0)
        self.assertEqual(self.prompts, [])

    def test_invalid_quote_interrupted_and_truncated_model(self):
        rid = self.enqueue()
        self.execute(answer=notify('body-unselected'))
        self.verify(rid, 'incomplete')

        async def interrupted():
            raise RuntimeError('私密字段')

        for key, options in [('broken', dict(observe=interrupted)), ('length', dict(finish='length')),
                             ('eof', dict(finish=None))]:
            rid = self.enqueue(key)
            self.execute(**options)
            self.verify(rid, None, status='failed')
        with self.sessions() as db:
            self.assertIsNone(db.get(FollowupState, self.key).last_success_run_id)

    def test_cancel_run_and_stop_plan_during_stream(self):
        rid = self.enqueue()

        async def cancel():
            with self.sessions() as db:
                ChatRunService(db).cancel(rid, 'owner')

        self.execute(answer='{', observe=cancel)
        self.verify(rid, None, status='cancelled')
        self.assertEqual(len(self.prompts), 1)
        rid = self.enqueue('stop')

        async def stop():
            self.assertEqual(self.client.post(self.path + '/cancel').status_code, 200)

        self.execute(observe=stop)
        self.verify(rid, 'superseded')

    def test_recovery_ignores_old_worker_and_settles_once(self):
        rid = self.enqueue()

        async def takeover():
            with self.sessions.begin() as db:
                db.get(ChatRun, rid).lease_expires_at = utcnow() - timedelta(seconds=1)
            with self.sessions() as db:
                self.assertEqual(ChatRunService(db).reconcile(), 1)
            replacement = self.worker(answer=dict(action='quiet', reason='接管后核验', events=[]))
            self.assertTrue(await replacement.run_once('background'))

        self.execute(observe=takeover)
        chat, check = self.verify(rid, 'quiet')
        self.assertEqual((chat.lease_version, chat.model_attempts, check.reason), (2, 2, '接管后核验'))

    def test_revision_change_and_read_revocation_during_stream(self):
        async def replace_source():
            with self.sessions.begin() as db:
                db.get(ProjectFile, 'selected').parsed_text = '已变化'

        async def revoke():
            with self.sessions.begin() as db:
                db.add(WorkspaceToolSetting(project_id='p', tool_key='workspace.files.read', is_enabled=False))

        for key, observe in [('changed', replace_source), ('revoked', revoke)]:
            rid = self.enqueue(key)
            self.execute(observe=observe)
            self.verify(rid, 'superseded')

    def test_revocation_after_preparation_prevents_provider_call(self):
        rid = self.enqueue()
        original = ChatRunService.start_generation

        def revoke(service, *args, **kwargs):
            started = original(service, *args, **kwargs)
            with self.sessions.begin() as db:
                db.add(WorkspaceToolSetting(project_id='p', tool_key='workspace.files.read', is_enabled=False))
            return started

        with patch.object(ChatRunService, 'start_generation', revoke):
            self.execute()
        self.verify(rid, 'superseded')
        self.assertEqual(self.prompts, [])

    def test_input_budget_and_sensitive_text_never_reach_model(self):
        from app.services.context_governance_service import ContextBudgetExceeded, ContextGovernanceService

        rid = self.enqueue()
        with patch.object(ContextGovernanceService, 'require_fit', side_effect=ContextBudgetExceeded):
            self.execute()
        chat, _ = self.verify(rid, 'incomplete')
        self.assertEqual(chat.model_attempts, 0)
        with self.sessions.begin() as db:
            db.get(ProjectFile, 'selected').parsed_text = 'authorization: example'
        rid = self.enqueue('private')
        self.execute()
        self.verify(rid, 'incomplete')
        self.assertEqual(self.prompts, [])

    def test_event_limit_rolls_back_card_and_state(self):
        rid = self.enqueue()
        with patch('app.services.chat_run_service.settings', replace(settings, chat_run_event_max_bytes=1)):
            self.execute()
        chat, _ = self.verify(rid, None, status='failed')
        self.assertEqual(chat.error_code, 'output_budget_exhausted')
        with self.sessions() as db:
            self.assertIsNone(db.get(FollowupState, self.key).last_success_run_id)
