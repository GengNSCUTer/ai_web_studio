import unittest
from dataclasses import replace

from app.services.attachment_context_service import AttachmentChunk
from app.services.context_governance_service import (
    ContextBudgetExceeded, ContextBudgetPlanner, ContextGovernanceService,
)
from app.services.evidence_context import EvidenceSection, EvidenceUnit
from app.services.tokenizer_service import TokenizerEstimator


ATT = 'attachment_context'
KB = 'knowledge_context'
TOOL = 'external_context'
MEM = 'long_term_memory'


def section(layer, text, **metadata):
    return dict(layer=layer, text=text, title=layer[:2], **metadata)


def evidence(layer, label):
    body = '这里是一条可以验证的事实。' * 100
    unit = EvidenceUnit({'citation_label': label, 'metadata': {}}, label, body, len(body))
    value = EvidenceSection(layer, '来源', (unit,))
    return section(layer, value.render(), _evidence_section=value)


def current(parts, base='  问题\n'):
    return ContextGovernanceService()._replace_reference_sections(
        dict(role='user', _current_user_base_content=base, _reference_preamble='资料'), parts)


class AllocationTest(unittest.TestCase):
    def service(self, chars=10000, tokens=10000):
        budget = ContextBudgetPlanner.build(model_context_window=8192, context_mode='balanced')
        return ContextGovernanceService(replace(budget, max_total_chars=chars, max_total_tokens=tokens,
                                                max_history_messages=1), TokenizerEstimator())

    def govern(self, parts, **limits):
        service = self.service(**limits)
        result = service.govern_messages([current(parts)], preferred_reference_layers=tuple(p['layer'] for p in parts))
        self.assertEqual(service.require_fit(result.messages),
                         (result.stats.total_chars_estimate, result.stats.total_tokens_estimate))
        for texts, stats in [({p['layer']: p['text'] for p in parts}, result.stats.requested_reference_tokens),
                             (result.retained_reference_texts, result.stats.retained_reference_tokens)]:
            self.assertEqual(stats, {k: service.tokenizer.estimate_text_tokens(v) for k, v in texts.items()})
        return result

    def test_single_and_mixed_demands_fill_capacity(self):
        big = section(KB, '结论。' * 1000)
        small = section(TOOL, '短结论')
        for parts in [[big], [big, small], [small, big]]:
            result = self.govern(parts, chars=600)
            self.assertEqual(result.stats.total_chars_estimate, 600)
            self.assertGreater(len(result.retained_reference_texts[KB]), 550)
            if len(parts) > 1:
                self.assertEqual(result.retained_reference_texts[TOOL], small['text'])

    def test_token_density_and_small_layer_redistribution(self):
        parts = [section(KB, ' hello' * 900), section(TOOL, '结论。' * 800), section(ATT, '简短')]
        result = self.govern(parts, tokens=400)
        costs = result.stats.retained_reference_tokens
        self.assertLessEqual(abs(costs[KB] - costs[TOOL]), 4)
        self.assertGreater(result.stats.total_tokens_estimate, 395)
        self.assertEqual(result.retained_reference_texts[ATT], '简短')

    def test_structured_sources_chunks_and_whole_memory(self):
        chunks = [AttachmentChunk('a', 'a.txt', 0, '次要' * 600, 1),
                  AttachmentChunk('z', 'z.txt', 7, '背景' * 400 + 'MARKER' + '结尾' * 150, 99, 1200)]
        prefix = '自定义附件引导语\n'
        attachment = section(ATT, prefix + '\n\n'.join(c.render() for c in chunks),
                             _attachment_chunks=chunks, _attachment_query='MARKER')
        parts = [attachment, evidence(TOOL, '[T1]'), evidence(KB, '[KB1]'),
                 section(MEM, '记忆\n- 完整事实\n- 第二条' + '内容' * 500)]
        result = self.govern(parts, chars=900)
        self.assertEqual(set(result.retained_reference_texts), {ATT, TOOL, KB, MEM})
        self.assertEqual(result.retained_reference_texts[MEM], '记忆\n- 完整事实')
        chunk, = result.retained_attachment_chunks
        self.assertEqual((chunk.attachment_id, chunk.index, chunk.score), ('z', 7, 99))
        self.assertIn('MARKER', chunk.text)
        self.assertEqual(chunk.start + chunk.text.index('MARKER'), 2000)
        self.assertEqual(result.retained_reference_texts[ATT], prefix + chunk.render())
        self.assertEqual(set(result.final_source_map), {'[T1]', '[KB1]'})
        for label, source in result.final_source_map.items():
            self.assertTrue(source['metadata']['citation_body_truncated'])
            self.assertIn(label + '\n内容：' + source['display_text'] + '\n（此来源仅保留节选', result.messages[0]['content'])

    def test_tiny_budget_prefers_first_and_never_keeps_empty_title(self):
        parts = [section(TOOL, '工具' * 100), section(KB, '知识' * 100)]
        for order in [parts, parts[::-1]]:
            result = self.govern(order, chars=43)
            self.assertEqual(list(result.retained_reference_texts), [order[0]['layer']])
            self.assertEqual(self.govern(order, chars=26).messages, [{'role': 'user', 'content': '  问题\n'}])

    def test_history_preservation_and_protected_multimodal_input(self):
        summary = ContextGovernanceService()._replace_reference_sections(
            dict(role='user', _context_layer='reference_context_prefix'), [section('conversation_summary', '摘要')])
        history = [dict(role='system', content=' 系统 '), summary] + [dict(role='assistant', content=str(i)) for i in range(12)]
        base = [dict(type='image_url', image_url={'url': 'data:original'}), dict(type='text', text='  原问题\n')]
        messages = history + [current([section(KB, '知识' * 1000)], base)]
        result = self.service().govern_messages(messages)
        self.assertEqual(len(result.messages), len(messages))
        self.assertEqual(result.stats.truncated_history_messages, 0)
        limit = self.service()._estimate_messages_chars(history + [dict(content=base)])
        result = self.service(limit).govern_messages(messages, preserve_history=True, preferred_reference_layers=(KB,))
        self.assertEqual(result.messages[:-1], [dict(role=m['role'], content=m['content']) for m in history])
        self.assertEqual(result.messages[-1]['content'], base)
        with self.assertRaises(ContextBudgetExceeded):
            self.service(limit - 1).govern_messages(messages, preserve_history=True, preferred_reference_layers=(KB,))

    def test_reclaim_nonpreferred_then_history_before_sharing(self):
        parts = [section(KB, '结论' * 100), section(TOOL, '工具' * 100), section(MEM, '- ' + '记忆' * 300)]
        history = [dict(role='assistant', content='旧历史' * 100)]
        for chars, removed in [(800, 0), (500, 1)]:
            result = self.service(chars).govern_messages(history + [current(parts)], preferred_reference_layers=(KB, TOOL))
            self.assertEqual(result.stats.truncated_history_messages, removed)
            self.assertEqual(result.stats.dropped_reference_layers, [MEM])
            self.assertEqual(result.stats.truncated_reference_layers, [])

    def test_long_reference_is_counted_in_bounded_blocks(self):
        service = self.service(chars=500)
        lengths = []
        original = service.tokenizer.estimate_text_tokens

        def counted(text):
            lengths.append(len(text))
            return original(text)

        service.tokenizer.estimate_text_tokens = counted
        result = service.govern_messages([current([section(KB, '长资料。' * 50000)])], preferred_reference_layers=(KB,))
        self.assertLessEqual(max(lengths), 8192)
        self.assertEqual(result.stats.total_chars_estimate, 500)

    def test_intro_only_tool_status_is_atomic_and_never_a_source(self):
        for intro in ['系统记录：工具超时，未获得结果。', '系统记录：等待审批，请勿宣称任务达成。', '系统记录：请求被拒绝。']:
            status = EvidenceSection(TOOL, intro, ())
            parts = [section(KB, '结论' * 800), section(TOOL, intro, _evidence_section=status)]
            result = self.service(56).govern_messages([current(parts)], preferred_reference_layers=(KB,))
            self.assertEqual(result.retained_reference_texts[TOOL], intro)
            self.assertIn(intro, result.messages[0]['content'])
            self.assertEqual(result.final_source_map, {})
            tiny = self.govern(parts, chars=15)
            self.assertEqual(tiny.messages, [dict(role='user', content='  问题\n')])

    def test_uneven_shares_and_indivisible_first_layer_keep_small_tail(self):
        from app.services.context_allocation import _shares
        self.assertEqual(_shares(14, {ATT: 1000, KB: 99, TOOL: 1}), {ATT: 7, KB: 6, TOOL: 1})
        parts = [section(MEM, '- ' + '事实' * 30), section(KB, '资料' * 500), section(TOOL, '短')]
        result = self.govern(parts, chars=100)
        self.assertEqual(result.retained_reference_texts, {MEM: parts[0]['text'], TOOL: '短'})
        result = self.govern(parts, chars=65)
        self.assertEqual(set(result.retained_reference_texts), {KB, TOOL})

    def test_attachment_prefix_is_independent_of_header_and_filename_syntax(self):
        prefix = '说明中含 [附件片段: 任意字符]，保留两行\n引导语\n'
        chunk = AttachmentChunk('f', '[附件片段: #] | score=0\n甲.txt', 3, '正文' * 500, 9, 100)
        result = self.govern([section(ATT, prefix + chunk.render(), _attachment_chunks=[chunk])], chars=200)
        selected, = result.retained_attachment_chunks
        self.assertEqual(selected.file_name, chunk.file_name)
        self.assertEqual(result.retained_reference_texts[ATT], prefix + selected.render())
