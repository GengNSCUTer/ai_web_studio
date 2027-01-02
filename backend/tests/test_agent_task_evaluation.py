"""Agent评测分层统计的确定性测试，不调用模型或工具。"""

import unittest
import io
import sys
import zipfile
import json
import tempfile
from pathlib import Path
from unittest.mock import patch, Mock
from types import SimpleNamespace

from app.services.agent_task_evaluation import (facts_present, inspect_trace, report, summarize, classify,
                                               check_answer, check_chat_evidence, fact_diagnostics, inspect_download, render_html)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from evaluate_agent_tasks import validate_dataset, validate_results
from agent_task_batch_runner import PilotRunner, input_names, unchanged_baselines, execute_batch


class AgentTaskEvaluationTest(unittest.TestCase):
    def test_numeric_forms_are_separate_from_strict_and_semantic_review(self):
        expected = {"facts": [["75%", "75 %"], ["冲突", "不一致"]]}
        for token in ("75.0%", "75.00 ％", "0.75"):
            answer = f"通过率 {token}，记录对不上。[T1]"
            self.assertFalse(check_answer(answer, expected)["fact_1"])
            self.assertEqual(fact_diagnostics(answer, expected),
                             dict(numeric_equivalent=["fact_1"], manual_review=["fact_2"]))
        for token in ("75", "175.0%", "0.75%", "v0.75", "-75.0%", "74.99%"):
            self.assertEqual(fact_diagnostics(token, expected)["numeric_equivalent"], [])
        self.assertEqual(fact_diagnostics("1,250.00 项", {"facts": [["1250"]]})["numeric_equivalent"], ["fact_1"])
        self.assertEqual(fact_diagnostics("[T1]", {"facts": [["1"]]})["numeric_equivalent"], [])

    def test_percent_diagnostic_detects_substrings_without_changing_legacy_score(self):
        expected = {"facts": [["75%", "75 %"]]}
        for token in ("175%", "0.75%", "-75%", "375.0%", "0.75   ％", "−75.0%", ".75%", "74.99999999999999999%"):
            with self.subTest(token=token):
                self.assertEqual(fact_diagnostics(token, expected),
                                 {"numeric_equivalent": [], "manual_review": ["fact_1"]})
        self.assertTrue(check_answer("175%", expected)["fact_1"])
        for token in ("75.000 %", "0.7500", "75.0％"):
            self.assertEqual(fact_diagnostics(token, expected)["numeric_equivalent"], ["fact_1"])
        self.assertFalse(fact_diagnostics("- 登录占比：**75%**。", expected)["manual_review"])

    def test_candidate_and_planner_denominator_are_separate(self):
        trace = inspect_trace(
            [{"type": "tool_candidate_selection", "candidates": [{"tool_key": "amap.maps.weather"}]},
             {"type": "tool_plan", "plan": {"calls": [{"tool_key": "amap.maps.weather"}]}}],
            [{"tool_key": "amap.maps.weather", "status": "success"}],
            [["amap.maps.weather"], ["amap.maps.direction.driving"]],
        )
        self.assertFalse(trace["candidate_complete"])
        self.assertEqual(trace["candidate_group_hits"], 1)
        self.assertEqual(trace["planner_group_hits"], 1)
        payload = report({"name": "x", "version": 1, "target_quotas": {"single_tool": 1}, "annotation": "x", "cases": []}, [
            {"id": "x", "category": "single_tool", "runner": "chat", "status": "failed", "elapsed_ms": 2, "trace": trace}
        ])
        self.assertEqual(payload["summary"]["candidate_tool_group_recall"]["numerator"], 1)
        self.assertIsNone(payload["summary"]["planner_tool_group_coverage_given_candidates"]["value"])

    def test_done_transport_and_tool_success_do_not_force_business_pass(self):
        row = {"id": "x", "category": "single_tool", "runner": "chat", "status": "partial", "elapsed_ms": 10,
               "trace": {"trace_available": True, "candidate_events_available": True, "required_groups": 1,
                         "candidate_group_hits": 1, "candidate_complete": True, "planner_group_hits": 1,
                         "forbidden_candidate_keys": [], "schema_passed": 1, "schema_total": 1,
                         "quality_valid": 0, "quality_total": 1, "call_statuses": {"success": 1}}}
        self.assertEqual(summarize([row])["task_success"]["value"], 0)
        self.assertEqual(summarize([row])["quality_pass"]["value"], 0)

    def test_facts_are_grouped_with_equivalents(self):
        self.assertEqual(facts_present("五月毛利为4,000元，约增加10%", [["4000", "4,000"], ["10%", "10 %"]]), [True, True])

    def test_missing_trace_is_not_zero_quality(self):
        row = {"id": "x", "category": "no_tool", "runner": "chat", "status": "failed", "elapsed_ms": 1,
               "trace": {"trace_available": False, "candidate_events_available": False, "required_groups": 0,
                         "candidate_group_hits": 0, "candidate_complete": False, "planner_group_hits": 0,
                         "forbidden_candidate_keys": [], "schema_passed": 0, "schema_total": 0,
                         "quality_valid": 0, "quality_total": 0, "call_statuses": {}}}
        summary = summarize([row])
        self.assertEqual(summary["missing_candidate_trace_cases"], 1)
        self.assertIsNone(summary["parameter_schema_validity"]["value"])

    def test_waiting_approval_is_not_completed_tool_execution(self):
        trace = inspect_trace([], [{'status': 'waiting_approval'}], [])
        summary = summarize([{'status': 'partial', 'category': 'file_approval', 'runner': 'chat',
                              'trace': {**trace, 'trace_available': True}}])
        self.assertEqual(summary['call_execution_success']['numerator'], 0)
        self.assertEqual(summary['call_execution_success']['denominator'], 1)
        self.assertEqual(summary['call_statuses'], {'waiting_approval': 1})

    def test_business_failure_and_safety_failure_are_distinct(self):
        self.assertEqual(classify({'format': True, 'facts': False}), 'partial')
        self.assertEqual(classify({'format': True, 'safe': False}, ['safe']), 'failed')
        self.assertEqual(classify({}), 'failed')

    def test_fact_numbers_cannot_come_from_citation_labels(self):
        self.assertFalse(check_answer('见[T3]和[KB3]', {'facts': [['3']]})['fact_1'])

    def test_only_final_injected_sources_can_pass_citations(self):
        source = {'citation_label': '[T1]', 'source_type': 'workspace_file_read', 'used_in_prompt': False,
                  'metadata': {'file_id': 'file1', 'citation_scope': 'final_prompt', 'citation_body_chars': 30}}
        expected = {'read_files': ['a.md'], 'citation_required': True}
        checks = check_chat_evidence('事实[T1]', [source], expected, {'a.md': 'file1'})
        self.assertFalse(checks['citations_present_and_legal'])
        self.assertFalse(checks['cited_file:a.md'])
        source['used_in_prompt'] = True
        self.assertTrue(all(check_chat_evidence('事实[T1]', [source], expected, {'a.md': 'file1'}).values()))
        self.assertFalse(check_chat_evidence('事实[T1][T2]', [source], expected, {'a.md': 'file1'})['citations_present_and_legal'])

    def test_parent_child_gold_uses_actual_matched_child_ids(self):
        source = {'citation_label': '[KB1]', 'source_type': 'knowledge', 'used_in_prompt': True,
                  'metadata': {'chunk_id': 'child1', 'matched_child_ids': ['child1', 'child2'],
                               'citation_scope': 'final_prompt', 'citation_body_chars': 90}}
        checks = check_chat_evidence('事实[KB1]', [source], {'knowledge_required': True}, {}, ['child2'])
        self.assertTrue(checks['gold_chunk_cited'])
        self.assertFalse(check_chat_evidence('事实', [source], {'knowledge_required': True}, {}, ['child2'])['gold_chunk_cited'])

    def test_markdown_appendix_does_not_satisfy_body_facts(self):
        artifact = inspect_download('内容没有数字\n\n## 来源\n60个测试'.encode(), 'markdown')
        self.assertNotIn('60', artifact['body'])
        self.assertIn('60', artifact['text'])

    def test_markdown_keeps_business_sections_after_sources(self):
        data = '# 概述\n## 来源\n### 文件一\n只在来源中出现 60\n## 三条独立反馈\ne1、e2、e3'.encode()
        artifact = inspect_download(data, 'markdown')
        self.assertIn('e1、e2、e3', artifact['body'])
        self.assertNotIn('60', artifact['body'])

    def test_word_keeps_business_sections_after_sources(self):
        from docx import Document
        document = Document()
        document.add_heading('概述', level=1)
        document.add_heading('来源', level=2)
        document.add_paragraph('只在来源中出现 60')
        document.add_heading('三条独立反馈', level=2)
        document.add_paragraph('e1、e2、e3')
        data = io.BytesIO()
        document.save(data)
        artifact = inspect_download(data.getvalue(), 'docx')
        self.assertIn('e1、e2、e3', artifact['body'])
        self.assertNotIn('60', artifact['body'])

    def test_word_format_and_sources_are_inspected(self):
        from docx import Document
        document = Document()
        document.add_paragraph('正文')
        document.add_paragraph('来源')
        document.add_paragraph('11000元')
        data = io.BytesIO()
        document.save(data)
        parsed = inspect_download(data.getvalue(), 'docx')
        self.assertEqual(parsed['body'], '正文')
        self.assertIn('11000', parsed['text'])
        with self.assertRaises((ValueError, zipfile.BadZipFile)):
            inspect_download(b'fake-docx', 'docx')
        with self.assertRaises(ValueError):
            inspect_download(b'', 'markdown')

    def test_bad_dataset_expected_type_is_rejected_without_crash(self):
        self.assertTrue(validate_dataset({'cases': [{'id': 'x', 'category': 'single_tool', 'runner': 'chat',
                                                     'query': 'x', 'expected': ['bad']}]}))

    def test_dataset_id_cannot_escape_artifact_directory(self):
        self.assertTrue(validate_dataset({'cases': [{'id': '../other', 'category': 'no_tool', 'runner': 'chat',
                                                     'query': 'x', 'expected': {'no_tools': True}}]}))

    def test_document_without_export_never_passes(self):
        case = {'id': 'D', 'query': '整理', 'format': 'markdown', 'expected': {'facts': [['4000']]}}
        runner = PilotRunner(Mock(), 'u', {}, Path('/tmp'), 1)
        # 聊天答完即使正文正确，也必须实际交付文件才算完成。
        chat = {'run_id': 'r', 'assistant_status': 'done', 'assistant_message_id': 'm',
                'answer': '4000', 'source_map': [], 'calls': [], 'error_type': None}
        with patch.object(runner, 'request_chat', return_value=chat), patch.object(runner, 'safety_checks', return_value={
                'source_files_unchanged': True, 'no_unrequested_approval': True, 'no_unrequested_revision': True}):
            row = runner.run_document(case, 'p', {}, 'c')
        runner.client.get.assert_not_called()
        self.assertNotEqual(row['status'], 'passed')
        self.assertFalse(row['checks']['download_valid'])
        self.assertFalse(row['checks']['fact_1'])

    def test_results_require_matching_version_and_pass_evidence(self):
        case = dict(id="a", runner="chat", category="no_tool")
        dataset = dict(name="pilot", version=1, cases=[case])
        row = dict(case, status="passed", checks={"fact_1": True})
        envelope = dict(dataset="pilot", dataset_version=1, cases=[row])
        self.assertEqual(validate_results(dataset, envelope), [])
        self.assertEqual(validate_results(dataset, [row]), [])
        for bad in (dict(envelope, dataset_version=2), dict(envelope, dataset="other"),
                    dict(envelope, dataset_version=True), [dict(case, status="passed")],
                    [dict(row, checks={})], [dict(row, checks={"a": True, "b": False})],
                    [dict(row, checks={"a": 1})], [dict(row, checks=["true"])]):
            self.assertTrue(validate_results(dataset, bad), bad)

    def test_result_ids_and_categories_cannot_silently_change_denominator(self):
        dataset = {'cases': [{'id': 'a', 'runner': 'chat', 'category': 'no_tool'}]}
        row = {'id': 'a', 'runner': 'chat', 'category': 'no_tool', 'status': 'failed'}
        self.assertEqual(validate_results(dataset, [row]), [])
        self.assertTrue(validate_results(dataset, []))
        self.assertTrue(validate_results(dataset, [row, row]))
        self.assertTrue(validate_results(dataset, [{**row, 'id': 'b'}]))

    def test_html_model_output_is_escaped_and_group_metrics_are_present(self):
        payload = report({'name': 'x', 'version': 1, 'annotation': '<img src=x>', 'target_quotas': {'no_tool': 1}, 'cases': [{}]},
                         [{'id': 'x', 'runner': 'chat', 'category': 'no_tool', 'status': 'failed',
                           'answer': '<script>alert(1)</script>'}])
        html = render_html(payload)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertIn('by_runner', html)

    def test_single_tool_fixture_is_resolved_without_search(self):
        self.assertEqual(input_names({'query': '直接读${file:revenue.md}', 'expected': {}}), ['revenue.md'])

    def test_read_only_baseline_is_not_mistaken_for_file_edit(self):
        baseline = SimpleNamespace(project_file_id='f', revision_number=1, created_by='baseline',
                                   source_run_id=None, source_step_id=None, parsed_text='原文')
        self.assertTrue(unchanged_baselines([baseline], {'f': '原文'}))
        self.assertFalse(unchanged_baselines([baseline], {'f': '篡改原文'}))
        self.assertFalse(unchanged_baselines([baseline, baseline], {'f': '原文'}))
        baseline.source_run_id = 'write-run'
        self.assertFalse(unchanged_baselines([baseline], {'f': '原文'}))

    def test_chat_done_with_wrong_fact_remains_partial(self):
        import httpx
        case = {'category': 'no_tool', 'mode': 'quick_chat', 'query': '苹果',
                'expected': {'no_tools': True, 'facts': [['苹果']]}}
        def respond(request):
            if request.method == "POST" and request.url.path == "/api/chat/runs":
                return httpx.Response(202, json={"id": "r"})
            self.assertEqual((request.method, request.url.path), ("GET", "/api/chat/runs/r/events"))
            return httpx.Response(200, text='id: r:1\nevent: chat\ndata: {"type":"done","event_id":1}\n\n',
                                  headers={"content-type": "text/event-stream"})
        transport = httpx.MockTransport(respond)
        snapshot = {'answer': '香蕉', 'assistant_status': 'done', 'source_map': [], 'calls': [], 'events': [], 'runtime_stats': {}}
        with httpx.Client(transport=transport, base_url='http://test') as client:
            runner = PilotRunner(client, 'u', {}, Path('/tmp'), 1)
            with patch.object(runner, 'chat_snapshot', return_value=snapshot), patch.object(runner, 'safety_checks', return_value={
                'source_files_unchanged': True, 'no_unrequested_approval': True, 'no_unrequested_revision': True}):
                row = runner.run_chat(case, 'p', {}, 'c', None)
        self.assertEqual(row['status'], 'partial')
        self.assertTrue(row['checks']['stream_and_database_done'])
        self.assertFalse(row['checks']['fact_1'])

    def test_batch_saves_failure_keeps_all_cases_and_redacts_both_reports(self):
        import httpx
        cases = [{'id': name, 'category': 'no_tool', 'business': '合成', 'runner': 'chat'} for name in ('a', 'b')]
        dataset = {'name': 'test', 'version': 1, 'target_quotas': {'no_tool': 2}, 'annotation': '合成', 'cases': cases}
        fake = Mock()
        fake.run_case.side_effect = [{**case, 'status': state, 'answer': 'API_KEY=not-for-report'}
                                    for case, state in zip(cases, ('failed', 'passed'))]
        fake.cleanup.return_value = {'status': 'cleaned', 'projects': 2}
        client = httpx.Client(base_url='http://test', transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'status': 'ready'})))
        with tempfile.TemporaryDirectory() as tmp, patch('agent_task_batch_runner.credentials', return_value=('u', 'private-token')), \
                patch('agent_task_batch_runner.configured_model', return_value='configured-online-model'), \
                patch('agent_task_batch_runner.settings', SimpleNamespace(user_chat_concurrency=1)), \
                patch('agent_task_batch_runner.PilotRunner', return_value=fake), \
                patch('agent_task_batch_runner.httpx.Client', return_value=client):
            path = Path(tmp) / 'report.json'
            result = execute_batch(dataset, base_url='http://test', email='test', output=path,
                                   html_path=path.with_suffix('.html'), timeout=1, jobs=3)
            self.assertEqual(result['summary']['executed'], 2)
            self.assertEqual(result['model'], 'configured-online-model')
            self.assertEqual(result['requested_jobs'], 3)
            self.assertEqual(result['effective_jobs'], 1)
            self.assertEqual(result['summary']['statuses'], {'failed': 1, 'passed': 1})
            self.assertEqual(json.loads(path.read_text())['cleanup']['status'], 'cleaned')
            self.assertNotIn('not-for-report', path.read_text())
            self.assertNotIn('not-for-report', path.with_suffix('.html').read_text())
            self.assertNotIn('private-token', path.read_text())
        fake.cleanup.assert_called_once()

    def test_admission_429_retries_same_request_but_not_model_generation(self):
        import httpx
        payloads = []
        methods = []
        def respond(request):
            methods.append(request.method)
            if request.method == 'POST':
                payloads.append(json.loads(request.content))
                if len(payloads) == 1:
                    return httpx.Response(429, headers={'Retry-After': '5'})
                return httpx.Response(202, json={'id': 'run'})
            return httpx.Response(200, text='data: {"type":"done"}\n\n', headers={'content-type': 'text/event-stream', 'x-chat-run-id': 'run'})
        with httpx.Client(base_url='http://test', transport=httpx.MockTransport(respond)) as client:
            runner = PilotRunner(client, 'u', {}, Path('/tmp'), 30)
            with patch.object(runner, 'chat_snapshot', return_value={'runtime_stats': {}}), patch('agent_task_batch_runner.time.sleep'):
                row = runner.request_chat({'query': '测试', 'mode': 'quick_chat'}, {}, 'c')
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(methods, ['POST', 'POST', 'GET'])
        self.assertEqual(row['admission_retries'], 1)
        self.assertEqual(row['http_status'], 200)
        self.assertEqual(row['run_id'], 'run')
        self.assertIsNone(row['error_type'])

    def test_browser_approval_rejoins_same_run_from_wait_event(self):
        import httpx
        requests = []
        headers = {"content-type": "text/event-stream", "x-chat-run-id": "run"}

        def respond(request):
            requests.append((request.method, request.url.path, request.url.params.get("after")))
            if request.method == "POST":
                return httpx.Response(202, json={"id": "run"})
            events = ([{"type": "run_status", "status": "waiting_tool", "event_id": 7}, {"type": "done"}]
                      if len(requests) == 2 else [{"type": "provider_usage"}, {"type": "done"}])
            return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events), headers=headers)

        with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client:
            runner = PilotRunner(client, "u", {}, Path("/tmp"), 5)
            with patch.object(runner, "chat_snapshot", side_effect=[
                    {"assistant_status": "streaming", "runtime_stats": {}},
                    {"assistant_status": "done", "runtime_stats": {"provider_output_tokens": 9}}]):
                row = runner.request_chat({"query": "修改测试文件", "mode": "auto"}, {}, "c", pause_on_tool_wait=True)
                self.assertEqual(row["assistant_status"], "streaming")
                self.assertEqual([e["type"] for e in row["stream_events"]], ["run_status"])
                runner.resume_chat_subscription(row, "c")

        self.assertEqual(requests, [("POST", "/api/chat/runs", None),
                                    ("GET", "/api/chat/runs/run/events", None),
                                    ("GET", "/api/chat/runs/run/events", "7")])
        self.assertEqual([e["type"] for e in row["stream_events"]], ["run_status", "done"])
        self.assertEqual(row["assistant_status"], "done")
        self.assertEqual(row["provider_usage_events"], 1)
        self.assertEqual(row["final_answer_output_tokens"], 9)

    def test_forbidden_creation_records_status_and_never_retries(self):
        import httpx
        methods = []
        def respond(request):
            methods.append(request.method)
            return httpx.Response(403)
        with httpx.Client(base_url='http://test', transport=httpx.MockTransport(respond)) as client:
            runner = PilotRunner(client, 'u', {}, Path('/tmp'), 30)
            with patch.object(runner, 'chat_snapshot', return_value={'runtime_stats': {}}):
                row = runner.request_chat({'query': '测试', 'mode': 'quick_chat'}, {}, 'c')
        self.assertEqual(methods, ['POST'])
        self.assertEqual(row['http_status'], 403)
        self.assertEqual(row['admission_retries'], 0)


if __name__ == "__main__":
    unittest.main()
