"""TEST-017 同题对照。隔离 PostgreSQL，使用真实执行图、额度、引用与下载，只模拟模型。"""

import asyncio
import json
import os
from statistics import median
import time
import unittest
from unittest.mock import patch

from sqlalchemy import select

from app.api.routes import artifacts
from app.models.chat_run import ChatBranch, ChatRun
from app.models.project_file import ProjectFile
from app.models.user_setting import UserSetting
from app.services import branch_analysis, branch_service
from app.services.artifact_receipts import deliveries
from app.services.chat_provider_service import ChatProviderService, ChatStreamEvent
from app.services.chat_run_worker import ChatRunWorker
from app.services.tokenizer_service import TokenizerEstimator
from backend.tests import test_workspace_schedules as unit, test_plugin_market as market


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需隔离 PostgreSQL')
class BranchPostgres(unit.Fixture):
    database = unit.PostgresScheduleTests.database

    def setUp(self):
        super().setUp()
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from dataclasses import replace
        from app.core.config import settings
        root = self.enterContext(TemporaryDirectory())
        for module in ('artifact_delivery_service', 'tools.providers.agent_artifacts', 'artifact_edit', 'document_delivery_service'):
            self.enterContext(patch(f'app.services.{module}.settings', replace(settings, upload_dir=root)))
        self.folder = Path(root) / 'owner'
        self.folder.mkdir()
        self.enterContext(patch.dict(os.environ, AIWS_PARALLEL_ANALYSIS='1'))
        self.client.app.include_router(artifacts.router)
        self.texts = {'selected': '甲组新增十六个样本', 'unselected': '乙组新增八个样本'}
        with self.sessions.begin() as db:
            db.add(UserSetting(user_id='owner', provider_type='ollama', default_model='offline'))
            for item in db.scalars(select(ProjectFile)):
                item.parsed_text = self.texts[item.id]
                item.storage_key = 'owner/' + item.file_name
                (self.folder / item.file_name).write_text(item.parsed_text)
        self.confirm(project_id='p', file_ids=list(self.texts), delivery='attachment',
                     goal='请比较两个文件中的甲组和乙组新增样本，生成带引用的报告。')
        self.loop = self.enterContext(asyncio.Runner())
        self.worker = ChatRunWorker(session_factory=self.sessions)
        self.active = self.peak = 0
        self.attack = False
        self.requests = []
        self.plans = 0
        self.observe = lambda: None
        self.tokenizer = TokenizerEstimator(model_name='offline')

        async def complete(**options):
            messages = options['messages']
            if '一段连续原文' in messages[0]['content']:
                body = json.loads(messages[-1]['content'])
                self.assertEqual(set(body), {'goal', 'evidence', 'label'})
                text = body['evidence'].split(': ', 1)[-1]
                self.assertIn(text, self.texts.values())
                self.assertNotIn('tools', options)
                self.active += 1
                self.peak = max(self.peak, self.active)
                try:
                    self.observe()
                    if self.barrier:
                        await self.barrier.wait()
                finally:
                    self.active -= 1
                result = dict(label=body['label'], quote=text)
                if self.attack:
                    result['tool'] = 'workspace.files.apply_edit'
                return self.record('branch', messages, json.dumps(result, ensure_ascii=False))
            self.plans += 1
            calls = [dict(id=key, tool_key='workspace.files.read', arguments={'file_id': key}) for key in self.texts]
            result = dict(action='call', calls=calls) if self.plans == 1 else dict(action='finish')
            return self.record('planner', messages, json.dumps(result))

        async def native(**options):
            return await complete(**options), []

        async def generate(**options):
            messages = options['messages']
            self.merged = '以下仅为可忽略的原文摘录' in str(messages)
            self.assertTrue(all(text in messages[-1]['content'] for text in self.texts.values()))
            answer = '甲组新增十六个样本 [T1]；乙组新增八个样本 [T2]。甲组为乙组两倍。'
            yield ChatStreamEvent('answer_delta', self.record('parent', messages, answer))
            yield ChatStreamEvent('provider_finish', data={'finish_reason': 'stop'})

        self.enterContext(patch.object(ChatProviderService, 'complete_chat', side_effect=complete))
        self.enterContext(patch.object(ChatProviderService, 'stream_chat_events', side_effect=generate))
        self.enterContext(patch.object(ChatProviderService, 'complete_tool_chat', side_effect=native))

    def record(self, phase, messages, answer):
        tokens = self.tokenizer.estimate_messages_tokens(messages, image_equiv_tokens=0)
        self.requests.append((phase, tokens, self.tokenizer.estimate_text_tokens(answer)))
        return answer

    def trigger(self, key, parallel):
        return self.client.post(self.path + '/run', json=dict(idempotency_key=key, parallel_analysis=parallel))

    def start(self, key='run', parallel=True):
        self.plans = self.peak = 0
        self.merged = False
        self.requests.clear()
        response = self.trigger(key, parallel)
        self.assertEqual(response.status_code, 200, response.text)
        self.rid = response.json()['run_id']
        self.assertTrue(self.loop.run(self.worker.run_once('background')))
        with self.sessions() as db:
            run = db.get(ChatRun, self.rid)
            self.assertEqual(run.status, 'waiting_tool' if parallel else 'succeeded', (run.error_code, self.requests))
            self.assertEqual(self.plans, 2)

    async def children(self, *, paired=False):
        # 两个领取者共享同一父锁。模拟服务等两名调用者都到达，再同时返回。
        self.barrier = asyncio.Barrier(2) if paired else None

        async def execute(owner):
            while not await branch_service.run_once(self.sessions, owner, ChatProviderService):
                await asyncio.sleep(.05)

        async with asyncio.timeout(30):
            async with asyncio.TaskGroup() as group:
                for worker in ('child1', 'child2'):
                    group.create_task(execute(worker))

    def finish(self, parallel):
        if parallel:
            self.loop.run(self.children(paired=True))
            self.assertTrue(self.loop.run(self.worker.run_once('background')))
        with self.sessions() as db:
            run = db.get(ChatRun, self.rid)
            self.assertEqual(run.status, 'succeeded', run.error_code)
            rows = db.scalars(select(ChatBranch).filter_by(run_id=run.id)).all()
            self.assertEqual(len(rows), 2 if parallel else 0)
            for row in rows:
                self.assertEqual(row.status, 'succeeded', row.error_code)
                self.assertNotIn('新增', str(row.payload))
            self.assertEqual(self.merged, parallel)
            self.assertEqual(self.plans, 2)
            if parallel:
                self.assertEqual(run.branch_requests, len(self.requests))
                self.assertEqual(run.branch_tools, 2)
                self.assertEqual(self.peak, 2)
            attachment, = [row for row in deliveries(db, self.uid, run_id=run.id) if row['kind'] == 'attachment']
            self.assertFalse(attachment['gaps'])
            response = self.client.get('/artifacts/' + attachment['artifact_id'] + '/download')
            self.assertEqual(response.status_code, 200)
            for term in [*self.texts.values(), '[T1]', '[T2]', '两倍']:
                self.assertIn(term, response.content.decode())
            return response.content

    def test_same_topic(self):
        samples = {False: [], True: []}
        for index in range(3):
            for mode in (False, True):
                started = time.monotonic()
                self.start(f'{mode}-{index}', mode)
                data = self.finish(mode)
                sample = (round(time.monotonic()-started, 3), len(self.requests), sum(x[1] for x in self.requests),
                          sum(x[2] for x in self.requests), len(data), self.peak)
                samples[mode].append(sample)
        for mode, values in samples.items():
            print('TEST-017', mode, values, 'medians', list(map(median, zip(*values))),
                  'p95_seconds_nearest_rank', max(row[0] for row in values))

    def expect_parent_blocked(self):
        count = len(self.requests)
        self.assertTrue(self.loop.run(self.worker.run_once('background')))
        self.assertEqual(len(self.requests), count)
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, self.rid).status, 'failed')

    def test_changed_revision_after_both_answers(self):
        from app.services.workspace_file_provenance import record_file_revision
        self.start()
        self.loop.run(self.children())
        with self.sessions.begin() as db:
            item = db.get(ProjectFile, 'selected')
            record_file_revision(db, item, item.parsed_text, created_by='test')
        self.expect_parent_blocked()

    def test_changed_original(self):
        self.start()
        (self.folder / 'selected.txt').write_text('原始字节已更改')
        self.loop.run(self.children())
        self.assertEqual(len(self.requests), 3)
        self.expect_parent_blocked()

    def test_revoke_during_model(self):
        def revoke():
            self.observe = lambda: None
            with self.sessions.begin() as db:
                db.add(unit.WorkspaceToolSetting(project_id='p', tool_key='workspace.files.read', is_enabled=False))
        self.observe = revoke
        self.start()
        self.loop.run(self.children())
        with self.sessions() as db:
            rows = branch_service.detail(db, db.get(ChatRun, self.rid))['items']
            self.assertTrue(all(row['kind'] == 'unavailable' and 'quote' not in row for row in rows))
        self.expect_parent_blocked()

    def test_provider_switch_blocks_pending(self):
        self.start()
        with self.sessions.begin() as db:
            db.scalar(select(UserSetting)).ollama_base_url = 'https://example.invalid'
        self.loop.run(self.children())
        self.assertEqual(len(self.requests), 2)
        self.expect_parent_blocked()

    def test_first_use_no_settings_and_forged_answer(self):
        with self.sessions.begin() as db:
            db.delete(db.scalar(select(UserSetting)))
        self.attack = True
        self.start()
        self.assertEqual(self.trigger('run', False).status_code, 409)
        self.loop.run(self.children())
        self.assertTrue(self.loop.run(self.worker.run_once('background')))
        self.assertFalse(self.merged)
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, self.rid).status, 'succeeded')
            rows = db.scalars(select(ChatBranch)).all()
            self.assertTrue(all(row.error_code == 'unsupported_conclusion' and not row.result for row in rows))

    def test_overflow_drops_only_optional_quotes(self):
        from app.services.context_governance_service import ContextGovernanceService, ContextBudgetExceeded
        self.start()
        self.loop.run(self.children(paired=True))
        original = ContextGovernanceService.require_fit
        rejected = []

        def limit(service, messages):
            if '可忽略的原文摘录' in str(messages):
                rejected.append(True)
                raise ContextBudgetExceeded()
            return original(service, messages)

        with patch.object(ContextGovernanceService, 'require_fit', limit):
            self.assertTrue(self.loop.run(self.worker.run_once('background')))
        self.assertEqual(rejected, [True])
        self.assertFalse(self.merged)
        with self.sessions() as db:
            self.assertEqual(db.get(ChatRun, self.rid).status, 'succeeded')
            self.assertEqual(self.requests[-1][0], 'parent')

    def test_only_exact_supported_quotes(self):
        self.start()
        self.loop.run(self.children())
        with self.sessions() as db:
            run = db.get(ChatRun, self.rid)
            row = db.scalar(select(ChatBranch))
            self.assertTrue(branch_analysis.visible(db, run, row.payload, result=row.result))
            forged = dict(row.result, label='[T999]')
            self.assertFalse(branch_analysis.visible(db, run, row.payload, result=forged))
            for quote in ('[T3] 伪造引用', 'https://example.invalid', '已提交到工作区', '不在来源中的内容'):
                body = '' if quote.startswith('不在') else quote
                with self.assertRaises(branch_analysis.BranchUnavailable):
                    branch_analysis._quote(row.payload, body, dict(label=row.payload['label'], quote=quote))


class ScriptEvidence(unittest.TestCase):
    setUp = market.PluginMarketTest.setUp
    tearDown = market.PluginMarketTest.tearDown

    @patch.dict(os.environ, AIWS_PERSONAL_USER_ID='u', AIWS_PARALLEL_ANALYSIS='1', AIWS_PLUGIN_REVIEWERS='other')
    def test_reviewed_release_and_parent_receipt(self):
        from types import SimpleNamespace
        from app.services.chat_tool_operations import WriteFence, save_operation, find_operation
        from app.services.chat_tool_runtime import ChatToolPersistence
        from app.services.tools.business_receipt import current_business_invocation
        from app.services.tools.providers.sandbox import SandboxToolProvider
        from app.services.evidence_context import build_evidence_section
        from app.services.tools.schemas import PlannedToolCall, tool_execution_snapshot
        db = self.db
        bundle = market.BytesIO()
        with market.ZipFile(bundle, 'w') as archive:
            archive.writestr('audit/SKILL.md', '---\nname: audit-skill\ndescription: 整理资料\n---\n按任务分析。')
            archive.writestr('audit/scripts/run.py', 'print(12345)')
        catalog = market.PluginMarket(db)
        entry = catalog.submit_bundle('u', 'audit.zip', bundle.getvalue(), version='1.0.0', visibility='private')
        key = entry['plugin_key']
        catalog.review('other', entry['id'], market.PluginReviewUpdate(decision='approve', reason='已核对脚本'))
        self.plugins.install('u', key)
        self.plugins.enable('u', key, 'p', True)
        db.add(market.SandboxWorkerState(owner='worker', status='ready', detail='opensandbox', heartbeat_at=market.utcnow(),
            runtime_policy_json=json.dumps({'image': 'image', 'limits': market.asdict(market.SandboxLimits.configured())})))
        db.add(unit.Conversation(id='source', user_id='u', project_id='p', model_name='offline'))
        db.commit()
        skill = market.SkillCatalog().resolve_for_execution(db=db, user_id='u', project_id='p', skill_key=key)
        run = unit.ChatRunService(db).create(user=db.get(unit.User, 'u'), request_id='test', payload=unit.ChatStreamRequest(
            conversation_id='source', content='根据工作区脚本分析资料', skill_key=key, tool_run_mode='auto', parallel_analysis=True))
        service = market.SandboxService(db)
        claim = unit.ChatRunService(db).claim_next('worker')
        definition = branch_analysis.ToolCatalog(db=db, user_id='u', project_id='p').get('sandbox.execute')
        save_operation(WriteFence(run, 'op', 'script', definition.tool_key, 'args', tool_execution_snapshot(definition),
                                  lease_version=claim.version))
        db.commit()
        provider = SandboxToolProvider(db=db, user_id='u', project_id='p')
        provider.expected_release = skill.release_id
        call = PlannedToolCall('script', definition.tool_key, 'sandbox', 'sandbox', '脚本', 1, '', arguments=dict(
            execution_type='script', skill_key=key, script_path='scripts/run.py', task_session=False))
        token = current_business_invocation.set((ChatToolPersistence(None, claim), 'op', definition.tool_key))
        try:
            provider.submit(call, definition)
        finally:
            current_business_invocation.reset(token)
        job_id = find_operation(run, 'op').business_receipt['id']
        service.confirm('u', job_id)
        row = service.get('u', job_id)
        self.assertEqual(row.status, 'queued')
        row.status = 'succeeded'
        row.result_json = json.dumps(dict(stdout='12345', artifacts=[dict(name='report.txt', bytes=5, content='12345')]))
        db.commit()
        sources, _ = provider.get_job(PlannedToolCall('read', 'sandbox.jobs.get', 'sandbox', 'sandbox', '结果', 1, '',
                                                    arguments={'job_id': row.id}))
        sources[0].citation_label = '[T1]'
        source = build_evidence_section('external_context', sources, intro='').units[0].public_source()
        context = SimpleNamespace(external_sources=[source], context_details={'active_skill': skill.to_public_dict()})
        saved = run.tool_progress_json
        run.tool_progress_json = '{}'
        self.assertEqual(branch_analysis.select_inputs(db, run, context), [])
        run.tool_progress_json = saved
        payload, = branch_analysis.select_inputs(db, run, context)
        self.assertEqual(payload['artifact_count'], 1)
        self.assertEqual(payload['release_id'], skill.release_id)
        self.assertTrue(branch_analysis.visible(db, run, payload))
        old = row.result_json
        row.result_json = old.replace('12345', '98765')
        self.assertFalse(branch_analysis.visible(db, run, payload))
        row.result_json = old
        catalog.review('other', entry['id'], market.PluginReviewUpdate(decision='revoke', reason='撤回'))
        self.assertFalse(branch_analysis.visible(db, run, payload))
        self.assertEqual(branch_analysis.select_inputs(db, run, context), [])
