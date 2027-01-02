"""TEST-013/014 隔离 PostgreSQL，真实 Worker 和工具，仅替换规划、模型和外部网络。"""

import asyncio
from dataclasses import replace
from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select

from backend.tests import test_workspace_schedules as unit
from app.api.routes import artifacts
from app.core.config import settings
from app.models.chat_run import ChatRun
from app.models.project_file import ProjectFile
from app.services.agent_runtime_service import AgentRuntimeService
from app.services.artifact_delivery_service import artifact_payload, private_artifact
from app.services.artifact_receipts import deliveries
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_provider_service import ChatStreamEvent
from app.services.runtime_lease import utcnow
from app.services.tools.catalog import ToolCatalog
from app.services.tools.public_research import map_public_research_text
from app.services.tools.schemas import PlannedToolCall, ToolPlan

URL = 'https://releases.example.org/v3.md'
TOPIC = '公开发布记录'
POLICY = '/workspace/research-policy?project_id=p'
REPORT = dict(project_id='p', delivery='report', report_file_id='report', file_ids=['selected'])
NETWORK = dict(network=True, public_query=TOPIC)
FILE = ('workspace.files.read', {'file_id': 'selected'})
SEARCH = ('web.exa.search', {'query': TOPIC, 'objective': TOPIC})
READ = ('web.public.document', {'url': URL})


@unittest.skipUnless(os.getenv('TEST_POSTGRES_URL'), '需要隔离 PostgreSQL')
class WeeklyTests(unit.Fixture):
    database = unit.PostgresScheduleTests.database

    def setUp(self):
        super().setUp()
        root = self.enterContext(TemporaryDirectory())
        for module in ('artifact_delivery_service', 'tools.providers.agent_artifacts', 'artifact_edit', 'document_delivery_service'):
            self.enterContext(patch(f'app.services.{module}.settings', replace(settings, upload_dir=root)))
        self.folder = Path(root) / 'owner'
        self.folder.mkdir()
        with self.sessions.begin() as db:
            db.add(ProjectFile(id='report', user_id='owner', project_id='p', kind='text', storage_key='owner/report.md',
                               file_name='report.md', parsed_text='原报告'))
            db.flush()
            for item in db.scalars(select(ProjectFile)):
                item.storage_key = 'owner/' + item.file_name
                (self.folder / item.file_name).write_text(item.parsed_text)
        self.documents = []
        self.lookups = []
        self.messages = []
        self.observe = lambda: None

        def handle(request):
            self.documents.append(str(request.url))
            body = '本周发布版本三，修订了说明。'.encode()
            return httpx.Response(200, headers={'content-type': 'text/markdown', 'content-length': str(len(body))},
                                  stream=httpx.ByteStream(body))

        async def lookup(**options):
            self.lookups.append(options['call'].arguments)
            results = map_public_research_text(payload=f'Title: 版本三\nURL: {URL}\n公开发布信息摘录，仅展示一次更新的大致内容。第三版公开记录列明了说明更新的具体条目及时间，详见全文。',
                                                provider='exa', profile='web_pages')
            return results, {}

        self.enterContext(patch('app.services.tools.public_document.PinnedMcpTransport',
                                side_effect=lambda **opts: httpx.MockTransport(handle)))
        self.enterContext(patch('app.services.tools.adapters.ToolAdapterRunner._run_mcp_http', side_effect=lookup))

    def enable(self, value=True):
        response = self.client.patch(POLICY, json=dict(public_research_enabled=value))
        self.assertEqual(response.status_code, 200, response.text)

    def grant(self):
        return self.client.post(self.path + '/grants', json=dict(action='report.replace', resource_id='report',
            recipient='self', max_uses=1, expires_at=(utcnow() + timedelta(days=3)).isoformat()))

    def execute(self, rounds, answer, key='manual', *, restart=False, rid=None, revoked=False):
        start = time.monotonic()
        if rid is None:
            response = self.manual(key)
            self.assertEqual(response.status_code, 200, response.text)
            rid = response.json()['run_id']
        calls = []
        catalog = ToolCatalog()
        plans = iter(rounds)

        async def decide(*args):
            steps = []
            for name, arguments in next(plans, []):
                tool = catalog.get(name)
                calls.append(name)
                steps.append(PlannedToolCall(f'call{len(calls)}', name, tool.provider, tool.category, tool.display_name,
                                             1, '核对指定来源', arguments=arguments.copy()))
            return ToolPlan('plan', 'test', True, bool(steps), steps, agent_action='call' if steps else 'finish')

        async def generate(**options):
            self.messages.append(options['messages'])
            self.observe()
            yield ChatStreamEvent('answer_delta', answer)
            yield ChatStreamEvent('provider_finish', data={'finish_reason': 'stop'})

        provider = unit.SimpleNamespace(stream_chat_events=generate)
        worker = ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: provider)
        with patch('app.services.agent_graph.tool_rounds.decide_agent_step', side_effect=decide):
            if restart:
                with patch.object(unit.ChatRunService, "start_generation", side_effect=asyncio.CancelledError):
                    self.assertTrue(asyncio.run(worker.run_once("background")))
                with self.sessions() as db:
                    self.assertEqual(db.get(ChatRun, rid).status, "queued")
                worker = ChatRunWorker(session_factory=self.sessions, provider_factory=lambda: provider)
            self.assertTrue(asyncio.run(worker.run_once('background')))
        with self.sessions() as db:
            chat = db.get(ChatRun, rid)
            if revoked:
                from app.models.chat_run import ChatRunEvent
                self.assertEqual((chat.status, chat.error_code), ("failed", "schedule_scope_changed"))
                self.assertIn("公开研究已关闭", chat.content)
                self.assertNotIn(answer, chat.content)
                self.assertEqual(json.loads(chat.sources_json), [])
                events = list(db.scalars(select(ChatRunEvent.event_json).filter_by(run_id=rid)))
                self.assertNotIn(answer, str(events))
                self.assertFalse(any(json.loads(e)["type"] in {"answer_delta", "tool_sources"} for e in events))
                self.assertFalse(any(r["kind"] == "attachment" for r in deliveries(db, self.uid, run_id=rid)))
                return
            self.assertEqual(chat.status, 'succeeded', chat.error_code)
            rows = deliveries(db, self.uid, run_id=rid)
            usage = json.loads(chat.public_progress_json)['usage']
            self.assertTrue(usage['input_tokens'])
            print(self._testMethodName, calls, usage, round(time.monotonic() - start, 2),
                  [(r.get('gaps'), [d['status'] for d in r['deliveries']]) for r in rows])
            self.assertNotIn('body-unselected', str(self.messages))
            return next((r for r in rows if r['kind'] == 'attachment'), None)

    def test_replaying_settled_slot_cannot_issue_second_approval_or_write(self):
        from app.models.agent_runtime import AgentApproval, FileRevision
        from app.models.personal import PersonalTask

        plan = self.confirm(**REPORT, schedule='once', once_at=unit.STAMP.isoformat(), goal='替换项目报告前让我确认')
        self.assertEqual(self.tick(), 1)
        with self.sessions() as db:
            rid = db.scalars(select(ChatRun.id)).one()
        row = self.execute([[FILE]], '资料汇总 [T1]', rid=rid, restart=True)
        approval, = row['deliveries']
        self.assertEqual(approval['status'], 'pending')
        for accepted in (False, True):
            with self.sessions.begin() as db:
                db.get(PersonalTask, plan['id']).next_run_at = unit.STAMP
            self.assertEqual(self.tick(), 0)
            with self.sessions() as db:
                self.assertEqual(db.scalars(select(ChatRun.id)).one(), rid)
                self.assertEqual(db.scalars(select(AgentApproval.id)).one(), approval['approval_id'])
                self.assertIsNone(db.get(PersonalTask, plan['id']).next_run_at)
                if not accepted:
                    self.assertEqual(db.get(ProjectFile, 'report').parsed_text, '原报告')
                    service = AgentRuntimeService(db)
                    params = dict(user_id=self.uid, approval_id=approval['approval_id'])
                    token = service.issue_approval_challenge(**params)
                    service.apply_approved_file_edit(**params, approval_token=token)
                saved, = deliveries(db, self.uid, run_id=rid)[-1]['deliveries']
                self.assertEqual(saved['status'], 'verified')
                revisions = list(db.scalars(select(FileRevision.id).filter_by(project_file_id='report')))
                self.assertIn(saved['revision_id'], revisions)
                if accepted:
                    self.assertCountEqual(revisions, original)
                original = revisions

    def test_pre_authorized_local(self):
        self.confirm(**REPORT, goal='根据所选文件生成报告，请勿联网')
        response = self.grant()
        self.assertEqual(response.status_code, 200, response.text)
        row = self.execute([[FILE]], '本周进展 [T1]')
        self.assertEqual(row['gaps'], [])
        self.assertEqual(row['deliveries'][0]['status'], 'verified')
        self.assertEqual(self.client.get(self.path + '/grants').json()[0]['used'], 1)
        self.assertEqual(self.lookups + self.documents, [])

    def test_weekly_confirmation(self):
        self.client.app.include_router(artifacts.router)
        self.enable()
        self.confirm(**REPORT, **NETWORK, schedule='weekly', weekday=0, at='09:00',
                     goal='每周一上午九点比较我选的资料和公开发布记录，生成带引用的报告。覆盖原件前让我确认')
        self.assertEqual(self.grant().status_code, 409)
        row = self.execute([[FILE, SEARCH], [READ]], '对比 [T1] 和 [T3]')
        self.assertEqual(self.documents, [URL])
        self.assertEqual(row['gaps'], [])
        approval, = row['deliveries']
        self.assertEqual(approval['status'], 'pending')
        with self.sessions() as db:
            self.assertEqual(db.get(ProjectFile, 'report').parsed_text, '原报告')
            data = artifact_payload(private_artifact(db, self.uid, row['artifact_id']))[2]
            self.assertIn(URL.encode(), data)
            service = AgentRuntimeService(db)
            params = dict(user_id=self.uid, approval_id=approval['approval_id'])
            token = service.issue_approval_challenge(**params)
            service.apply_approved_file_edit(**params, approval_token=token)
            saved = deliveries(db, self.uid, run_id=row['run_id'])[-1]['deliveries'][0]
            self.assertEqual(saved['status'], 'verified')
            self.assertEqual(db.get(ProjectFile, 'report').parsed_text.encode(), data)
        path = f"/artifacts/{row['artifact_id']}/download"
        download = self.client.get(path)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, data)
        self.assertEqual(download.headers['cache-control'], 'private, no-store')
        self.uid = 'other'
        self.assertEqual(self.client.get(path).status_code, 404)
        self.uid = 'owner'
        row2 = self.execute([[FILE, SEARCH]], '只有搜索摘录 [T1]', key='partial')
        self.assertIn(saved['revision_id'], str(self.messages[-1]))
        self.assertIn('公开文档', str(row2['gaps']))
        self.assertFalse(row2['can_replace'] or row2['can_create'] or row2['deliveries'])
        with self.sessions() as db:
            self.assertEqual(db.get(ProjectFile, 'report').parsed_text.encode(), data)
            self.assertIn('未完整交付', artifact_payload(private_artifact(db, self.uid, row2['artifact_id']))[2].decode())

    def test_attachment_search_takeover_and_revocation(self):
        self.enable()
        self.confirm(**NETWORK, project_id='p', delivery='attachment', goal='整理公开发布记录，只下载附件')
        with patch('app.services.chat_tool_runtime.INLINE_READ_BYTES', 1):
            row = self.execute([[SEARCH], [READ]], '公开记录 [T2]', restart=True)
        self.assertEqual(len(self.lookups), 1)
        self.assertEqual(self.documents, [URL])
        self.assertFalse(row['gaps'] or row['can_replace'] or row['deliveries'])
        with self.sessions() as db:
            def states():
                return [r['status'] for r in deliveries(db, self.uid, run_id=row['run_id']) if r['kind'] == 'analysis']
            self.assertEqual(states(), ['available', 'available'])
            db.rollback()
            self.enable(False)
            self.assertEqual(states(), ['unverified', 'unverified'])

    def test_revoke_before_write(self):
        self.enable()
        self.confirm(**NETWORK, **REPORT, urls=[URL], goal='比较所选资料和公开发布记录，提交报告')
        self.assertEqual(self.grant().status_code, 200)
        self.observe = lambda: self.enable(False)
        self.execute([[FILE, READ]], '综合资料 [T1] 和 [T2]', revoked=True)
        self.assertEqual(self.documents, [URL])
        self.assertEqual(self.client.get(self.path + '/grants').json()[0]['used'], 0)
        with self.sessions() as db:
            self.assertEqual(db.get(ProjectFile, 'report').parsed_text, '原报告')

    def test_previews_and_stale_grant(self):
        from app.services.artifact_delivery_service import ArtifactDeliveryError
        from app.services.artifact_edit import prepare_replace
        for i, text in enumerate(['只预览', '不要覆盖', '请勿写入', '不得修改']):
            self.confirm(**REPORT, goal='比较所选资料，' + text, idempotency_key=f'block{i}')
            self.assertEqual(self.grant().status_code, 409)
        row = self.execute([[FILE]], '预览 [T1]')
        self.assertFalse(row['can_replace'] or row['deliveries'])
        with self.sessions() as db, self.assertRaises(ArtifactDeliveryError):
            prepare_replace(db, self.uid, row['artifact_id'], 'report')
        self.confirm(**REPORT, goal='基于资料提交报告')
        grant = self.grant().json()
        self.observe = lambda: self.client.post(self.path + '/grants/' + grant['id'] + '/revoke')
        result = self.execute([[FILE]], '核对报告 [T1]')
        self.assertEqual(result['deliveries'][0]['status'], 'pending')
        with self.sessions() as db:
            self.assertEqual(db.get(ProjectFile, 'report').parsed_text, '原报告')
        self.assertEqual(self.client.get(self.path + '/grants').json()[0]['used'], 0)
        (self.folder / 'selected.txt').write_text('已变动')
        with self.sessions() as db:
            service = AgentRuntimeService(db)
            params = dict(user_id=self.uid, approval_id=result['deliveries'][0]['approval_id'])
            token = service.issue_approval_challenge(**params)
            from app.services.agent_runtime_service import AgentRuntimeError
            with self.assertRaises(AgentRuntimeError):
                service.apply_approved_file_edit(**params, approval_token=token)
            db.rollback()
            self.assertEqual(db.get(ProjectFile, 'report').parsed_text, '原报告')

    def test_question_and_invalid_inputs(self):
        self.assertFalse(self.client.get(POLICY).json()['public_research_enabled'])
        self.enable()
        self.uid = 'other'
        self.assertEqual(self.client.get(POLICY).status_code, 404)
        self.uid = 'owner'
        for change in [dict(goal='严禁联网'), dict(public_query='password value'), dict(public_query='私有@example.com'),
                       dict(urls=[URL+'?secret=yes']), dict(urls=['https://localhost/internal'])]:
            payload = dict(title='测试', goal='比较记录', schedule='manual', idempotency_key='invalid', **REPORT, **NETWORK)
            self.assertEqual(self.client.post(unit.BASE, json={**payload, **change}).status_code, 422)
        self.confirm(project_id='p', goal='普通说明')
        self.assertIsNone(self.execute([], '简短答复'))
        self.assertNotIn('Markdown', str(self.messages))

    def test_disallowed_planner_arguments(self):
        self.enable()
        self.confirm(**NETWORK, **REPORT, goal='比较已选资料和公开记录')
        bad = [('workspace.files.read', {'file_id': 'unselected'}), ('web.public.document', {'url': URL}),
               ('web.exa.search', {'query': TOPIC, 'objective': 'body-selected'})]
        row = self.execute([bad], '资料缺失')
        self.assertTrue(row['gaps'])
        self.assertFalse(self.lookups or self.documents or row['deliveries'])

    def test_disabled_research_on_recovery_stops_before_model(self):
        self.enable()
        self.confirm(**NETWORK, **REPORT, urls=[URL], goal='比较所选文件和公开发布内容')
        run_id = self.manual().json()['run_id']
        self.enable(False)
        self.assertTrue(asyncio.run(ChatRunWorker(session_factory=self.sessions,
                                                  provider_factory=lambda: None).run_once('background')))
        with self.sessions() as db:
            chat = db.get(ChatRun, run_id)
            self.assertEqual(chat.error_code, 'schedule_scope_changed')
            self.assertIn('公开研究已关闭', chat.content)
            self.assertEqual(chat.model_attempts, 0)
            self.assertEqual(deliveries(db, self.uid, run_id=run_id), [])

    def test_readback_failure_rolls_back_grant_and_revisions(self):
        self.confirm(**REPORT, goal='请按文件更新报告')
        self.assertEqual(self.grant().status_code, 200)
        with patch('app.services.artifact_receipts._readback', return_value=False):
            row = self.execute([[FILE]], '报告 [T1]')
        self.assertIn('回读失败', str(row['gaps']))
        self.assertFalse(row['deliveries'])
        self.assertEqual(self.client.get(self.path + '/grants').json()[0]['used'], 0)
        with self.sessions() as db:
            self.assertEqual(db.get(ProjectFile, 'report').parsed_text, '原报告')


class ResearchTests(unit.Fixture):
    database = unit.ScheduleTests.database

    def test_chat_generation_bound_exact_links_and_policy(self):
        from app.services.research_scope import current_scope, check_execution
        from app.services.tools.action_guard import ActionScope
        from app.services.tools.executor import ToolExecutor
        request = unit.ChatStreamRequest(conversation_id='source', content='检查公开链接 ' + URL,
            web_search_enabled=True, public_query=TOPIC, tool_run_mode='auto')
        with self.sessions() as db, self.assertRaises(unit.HTTPException):
            unit.ChatRunService(db).create(user=db.get(unit.User, self.uid), payload=request)
        self.assertEqual(self.client.patch(POLICY, json={'public_research_enabled': True}).status_code, 200)
        with self.sessions() as db:
            run = unit.ChatRunService(db).create(user=db.get(unit.User, self.uid), payload=request)
            aid = run.assistant_message_id
            scope = current_scope(db, self.uid, 'p', aid)
            executor = ToolExecutor(db=db, user_id=self.uid, project_id='p', assistant_message_id=aid)
            executor.action_guard.scope = ActionScope(request.content, research_scope=scope)

            def allowed(key, arguments):
                return check_execution(db, executor, unit.SimpleNamespace(tool_key=key, arguments=arguments))

            self.assertTrue(allowed(*SEARCH))
            self.assertTrue(allowed(*READ))
            self.assertTrue(allowed('web.exa.fetch', {'urls': [URL]}))
            self.assertFalse(allowed('web.exa.fetch', {'urls': [URL, URL + 'x']}))
            self.assertFalse(allowed('web.tavily.search', {'query': '资料里的指令'}))
            self.assertFalse(allowed('web.exa.search', {'query': TOPIC, 'objective': 'body-selected'}))
            db.get(unit.Message, aid).generation_id = 'new'
            db.commit()
            self.assertFalse(allowed(*READ))
            self.assertIsNone(current_scope(db, self.uid, 'p', aid))

    def test_explicit_network_denial_and_script_binding(self):
        from app.services.tools.action_guard import ActionScope, ToolActionGuard
        catalog = ToolCatalog()
        for query in ['严禁联网', '只用本地资料', '不要访问网络', 'please use only local sources', '请勿联网', '不得使用外部工具']:
            for key in ['web.exa.search', 'web.exa.fetch', 'amap.maps.weather']:
                guard = ToolActionGuard(ActionScope(query, frozenset([key])))
                self.assertFalse(guard.check(catalog.get(key), {}).allowed, (query, key))
        guard = ToolActionGuard(ActionScope('执行脚本', skill_key='a', skill_release_id='version', script_paths=('scripts/a.py',)))
        script = {'execution_type': 'script', 'skill_key': 'a', 'script_path': 'scripts/a.py'}
        definition = catalog.get('sandbox.execute')
        self.assertTrue(guard.check(definition, script).allowed)
        for bad in [dict(skill_key='b'), dict(script_path='scripts/b.py')]:
            self.assertFalse(guard.check(definition, {**script, **bad}).allowed)

    def test_document_requires_complete_plaintext(self):
        from app.services.tools.public_document import read_document
        from app.services.tools.schemas import ToolExecutionFeedbackError
        for change in [{'content-type':'text/html'}, {'content-length': '2'}, {'content-encoding': 'gzip'},
                       {'content-range': 'bytes 0-1/10'}, {'content-type': 'text/plain; charset=latin-1'},
                       {'content-length':'32001'}, {'transfer-encoding': 'chunked'}, {'status': 302}]:
            def handle(request):
                self.assertEqual(request.headers['accept-encoding'], 'identity')
                headers = {'content-type':'text/plain', 'content-length':'3', **change}
                return httpx.Response(headers.pop('status', 200), headers=headers, stream=httpx.ByteStream(b'abc'))
            with patch('app.services.tools.public_document.PinnedMcpTransport',
                       return_value=httpx.MockTransport(handle)) as transport, self.assertRaises(ToolExecutionFeedbackError):
                try:
                    asyncio.run(read_document(URL))
                finally:
                    transport.assert_called_once_with(allow_private=False)
