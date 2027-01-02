import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.services.attachment_context_service import PARTIAL_ATTACHMENT_GUIDANCE, AttachmentContextService
from app.services.chat_assembly_runtime import ChatAssemblyRuntime
from app.services.chat_context_assembly_service import ChatContextAssemblyService
from app.services.chat_stream_service import _summarize_context_details
from app.services.context_governance_service import ContextBudgetPlanner, ContextGovernanceService
from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools.schemas import ExternalContextResult, ExternalSource


class DynamicAssemblyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = ChatContextAssemblyService(db=Mock(), user_id='u', conversation_repo=Mock(),
            message_service=Mock(), tool_trace_repo=Mock())
        budget = ContextBudgetPlanner.build(model_context_window=32000, context_mode='balanced')
        tokenizer = TokenizerEstimator()
        runtime = SimpleNamespace(budget=budget, tokenizer=tokenizer,
            governance_service=ContextGovernanceService(budget, tokenizer), provider_type='openai-compatible',
            resolved_model='test', provider_api_key=None, base_url='https://test.invalid',
            settings=SimpleNamespace(temperature=0, top_p=1))
        user = SimpleNamespace(id='q', role='user', content='needle', generation_id='g', status='done', attachments=[])
        self.state = ChatAssemblyRuntime(SimpleNamespace(id='c', project_id=None, system_prompt='system'), [user],
            user, SimpleNamespace(id='a'), runtime, False, None, False)

    async def test_final_selection_drives_review_preview_warning_and_stream(self):
        state = self.state
        state.history_mode = 'current_turn_only'
        file = SimpleNamespace(kind='file', storage_path=None, mime_type='text/plain', id='f', file_name='doc', parsed_text='discard ' + 'x' * 1450 + ' needle tail')
        state.user_message.attachments = [file]
        service = AttachmentContextService()
        full = service.build_context(attachments=[file], query='needle', max_chars=10000)
        state.system_prompt = state.conversation.system_prompt
        self.service._preflight_context(state)
        runtime = state.runtime
        base = runtime.budget.max_total_chars - state.attachment_candidate_chars
        runtime.budget = replace(runtime.budget, max_total_chars=base + len(full.context_text) + 1,
                                 max_attachment_chars=10, max_attachment_tokens=10)
        governance = runtime.governance_service = ContextGovernanceService(runtime.budget, runtime.tokenizer)
        self.service.execute_tools = AsyncMock(wraps=self.service.execute_tools)
        with patch('app.services.chat_context_assembly_service.ChatSummaryCoverage'), \
                patch.object(AttachmentContextService, 'build_context', wraps=service.build_context) as read, \
                patch.object(governance, 'govern_messages', wraps=governance.govern_messages) as govern:
            result = await self.service.assemble(state)
        read.assert_called_once()
        self.assertEqual(read.call_args.kwargs['max_chars'], len(full.context_text) + 1)
        self.assertEqual(result.context_stats['budget_max_attachment_chars'], read.call_args.kwargs['max_chars'])
        self.assertEqual(result.context_stats['budget_max_attachment_tokens'], read.call_args.kwargs['max_tokens'])
        self.assertEqual(govern.call_count, 2)
        self.service.execute_tools.assert_awaited_once()
        review = result.context_details['review_attachment_context']
        self.assertIn('needle tail', review)
        self.assertNotIn('discard', review)
        self.assertIn('只覆盖部分原文', result.history_messages[0]['content'])
        self.assertIn(review, result.history_messages[-1]['content'])
        self.assertEqual(result.context_stats['attachment_chunks_selected'], 1)
        self.assertEqual(result.context_details['attachment_chunks'][0]['index'], 2)
        budget = _summarize_context_details(result.context_details)['context_budget']
        self.assertEqual(budget['input_used'], result.context_stats['prompt_total_tokens'])
        self.assertEqual(budget['input_remaining'], budget['input_limit'] - budget['input_used'])
        retained = budget['retained_reference_tokens']['attachment_context']
        self.assertEqual(retained, result.context_stats['attachment_context_tokens'])
        self.assertLess(retained, budget['requested_reference_tokens']['attachment_context'])

    async def test_dropped_attachment_keeps_review_without_exposing_body(self):
        state = self.state
        state.history_mode = 'current_turn_only'
        state.user_message.attachments = [SimpleNamespace(kind='file', storage_path=None, mime_type='text/plain',
            id='f', file_name='doc', parsed_text='secret ' * 100)]
        state.system_prompt = state.conversation.system_prompt
        self.service._preflight_context(state)
        runtime = state.runtime
        base = runtime.budget.max_total_chars - state.attachment_candidate_chars
        runtime.budget = replace(runtime.budget, max_total_chars=base + 200)
        runtime.governance_service = ContextGovernanceService(runtime.budget, runtime.tokenizer)
        with patch('app.services.chat_context_assembly_service.ChatSummaryCoverage'):
            result = await self.service.assemble(state)
        self.assertTrue(result.review_required)
        self.assertIn(PARTIAL_ATTACHMENT_GUIDANCE, result.history_messages[0]['content'])
        self.assertIsNone(result.context_details['review_attachment_context'])
        self.assertEqual(result.context_details['attachment_chunks'], [])
        self.assertEqual(result.context_stats['attachment_context_tokens'], 0)
        self.assertEqual(result.context_stats['prompt_attachment_context_injected'], 0)
        self.assertNotIn('secret', str(result.history_messages))

    async def test_small_planner_window_reuses_answer_reserve_without_raising_auto_basis(self):
        state = self.state
        state.tool_run_mode = 'auto'
        small = ContextBudgetPlanner.build(model_context_window=2048, context_mode='balanced',
                                           requested_output_tokens=1024, output_token_limit=900)
        with patch('app.services.chat_context_assembly_service.ExternalContextService') as external:
            build = external.return_value.build_context = AsyncMock(return_value=ExternalContextResult(None, [], [], {}, {}))
            for budget, expected in ((small, small.max_total_tokens + 900),
                                     (replace(small, max_total_tokens=1200), 2048)):
                with self.subTest(input_limit=budget.max_total_tokens):
                    state.runtime.budget = budget
                    await self.service.execute_tools(state)
                    planner = build.call_args.kwargs['planner_runtime']
                    self.assertEqual(planner.max_input_tokens, expected)
                    self.assertEqual(planner.max_output_tokens, 900)
                    self.assertEqual(planner.cumulative_input_basis, budget.max_total_tokens)

    async def test_only_selected_auto_chat_passes_thinking_to_planner(self):
        state = self.state
        with patch('app.services.chat_context_assembly_service.ExternalContextService') as external:
            build = external.return_value.build_context = AsyncMock(return_value=ExternalContextResult(None, [], [], {}, {}))
            for mode, selected in (('auto', True), ('auto', False), ('quick_chat', True)):
                state.tool_run_mode, state.thinking_enabled = mode, selected
                await self.service.execute_tools(state)
                planner = build.call_args.kwargs['planner_runtime']
                self.assertEqual(planner.thinking_enabled, selected and mode == 'auto')

    async def test_large_tool_and_selected_mcp_and_history_identity(self):
        state = self.state
        state.tool_run_mode = 'auto'
        state.query = 'needle'
        previous = SimpleNamespace(id='old', content=state.query)
        state.history_rows = [previous, SimpleNamespace(id='q', content=state.query)]
        state.resource_selections = [{'server_id': 's', 'uri': 'test'}]
        state.runtime.budget = replace(state.runtime.budget, max_attachment_chars=100)
        tool = ExternalSource('web', 'test', 'tool', 'tool ' * 2000 + 'end-tool')
        mcp = ExternalSource('mcp_resource', 'mcp_resource', 'doc', 'data ' * 2000 + 'end-mcp')
        with patch('app.services.chat_context_assembly_service.ExternalContextService') as external, \
                patch('app.services.chat_context_assembly_service.McpResourceService') as resources:
            build = external.return_value.build_context = AsyncMock(return_value=ExternalContextResult(None, [tool], [], {}, {}))
            resources.return_value.build_sources = AsyncMock(return_value=([mcp], []))
            await self.service.execute_tools(state)
        self.assertEqual(build.call_args.kwargs['recent_messages'], [previous])
        self.assertEqual(build.call_args.kwargs['max_chars'], state.runtime.budget.max_total_chars)
        self.assertIn('end-tool', state.external_context_result.context_text)
        self.assertIn('end-mcp', state.external_context_result.context_text)
        state.resource_selections = []
        state.memory_bundle = SimpleNamespace(diagnostics={})
        state.attachment_context_result = SimpleNamespace(context_text=None)
        state.summary_bundle = SimpleNamespace(summary=None)
        self.assertIn('external_context', self.service._preferred_reference_layers(state))
        section = state.external_context_result.evidence_section
        state.external_context_result = replace(state.external_context_result, evidence_section=replace(section, units=()))
        self.assertNotIn('external_context', self.service._preferred_reference_layers(state))
        state.external_context_result = ExternalContextResult('status', [], [], {}, {})
        self.assertNotIn('external_context', self.service._preferred_reference_layers(state))

    def test_budget_projection_omits_missing_or_invalid_counts_and_body(self):
        data = dict(input_limit=10, input_used=8, output_reserved=1, window=12, input_remaining=2,
                    requested_reference_tokens={'secret': 123, 'attachment_context': 3},
                    retained_reference_tokens={'knowledge_context': True, 'external_context': -1}, body='secret')
        def project():
            return _summarize_context_details({'context_budget': data}).get('context_budget')
        self.assertNotIn('secret', str(project()))
        self.assertEqual(project()['retained_reference_tokens'], {})
        data['window'] = False
        self.assertIsNone(project())
        del data['window']
        self.assertIsNone(project())
