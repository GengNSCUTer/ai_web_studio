import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from app.api.routes.uploads import PendingUpload, _persist_upload_batch
from app.core.config import Settings, settings
from app.services.attachment_context_service import AttachmentContextService
from app.services.chat_execution_service import ChatExecutionService
from app.services.chat_provider_service import ChatProviderService
from app.services.context_governance_service import ContextBudgetPlanner
from app.services.setting_service import SettingService
from app.services.file_parser_service import DocumentParseLimitExceeded, FileParserService
from app.services.knowledge_job_runtime import classify_job_error
from app.services.knowledge_parser_service import KnowledgeParserService
from app.services.tokenizer_service import TokenizerEstimator


class ContextBudgetBoundariesTest(unittest.TestCase):
    def test_input_margin_for_short_and_long_windows(self):
        defaults = {"conservative": 15, "balanced": 5, "long-context": 2}
        for raw in (None, "", "0", "17", "40"):
            with patch.dict(os.environ):
                if raw is None:
                    os.environ.pop("CONTEXT_INPUT_MARGIN_PERCENT", None)
                else:
                    os.environ["CONTEXT_INPUT_MARGIN_PERCENT"] = raw
                config = Settings()
            self.assertEqual(config.context_input_margin_percent, int(raw) if raw else None)
            for mode, default in defaults.items():
                self.assertEqual(SettingService.normalize_context_mode(mode), mode)
                for window, reserve in ((2, 1), (4096, 2048), (128_000, 8192)):
                    with self.subTest(raw=raw, mode=mode, window=window), patch("app.core.config.settings", config):
                        budget = ContextBudgetPlanner.build(model_context_window=window, context_mode=mode)
                        percent = int(raw) if raw else default
                        expected = max(1, (window - reserve) * (100 - percent) // 100)
                        self.assertEqual(budget.reserved_output_tokens, reserve)
                        self.assertEqual(budget.max_total_tokens, expected)
                        self.assertEqual(budget.max_attachment_tokens, expected)
                        self.assertEqual(budget.max_attachment_chars, budget.max_total_chars)
                        self.assertIsNone(budget.max_history_messages)
        self.assertEqual(SettingService.normalize_context_mode("unknown"), "balanced")

    def test_invalid_input_margin_rejected_at_settings_load(self):
        for raw in ("-1", "41", "5.0", "5%", "abc"):
            with self.subTest(raw=raw), patch.dict(os.environ, CONTEXT_INPUT_MARGIN_PERCENT=raw):
                with self.assertRaisesRegex(ValueError, "CONTEXT_INPUT_MARGIN_PERCENT"):
                    Settings()

    @patch("app.core.config.settings", replace(settings, context_input_margin_percent=None))
    def test_model_deployment_and_run_limits_are_applied_before_prompt_assembly(self):
        service = ChatExecutionService(db=Mock(), current_user=SimpleNamespace(id="u"))
        service.setting_service = Mock()
        service.setting_service.get_or_create_user_settings.return_value = SimpleNamespace(
            default_model="large", provider_type="openai-compatible", ollama_base_url=None,
            api_base_url="https://test.invalid/v1/", model_context_window=128_000, max_tokens=32_000,
        )
        limits = json.dumps([{"provider":"openai-compatible", "base_url":"https://test.invalid/v1", "model":"small",
                              "context_window":4096, "max_output_tokens":1000}])
        with patch("app.services.provider_capabilities.settings", replace(settings, provider_model_token_limits=limits)):
            small = service._build_runtime_config(SimpleNamespace(model_name="small"), output_token_limit=1500)
            large = service._build_runtime_config(SimpleNamespace(model_name="large"), output_token_limit=8192)
        self.assertEqual((small.budget.model_context_window, small.budget.reserved_output_tokens), (4096, 1000))
        self.assertEqual(small.budget.max_total_tokens, 2941)
        self.assertEqual(large.budget.max_total_tokens, 113817)

    def test_upload_preview_does_not_limit_attachment_search_and_respects_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "u" / "document.txt"
            text = "正文\n" * 30_000 + "\n    TAIL_MARKER"
            pending = PendingUpload("id", "document.txt", path.name, path, text.encode(), "text/plain", "file")
            item, = _persist_upload_batch([pending], user_id="u")
            self.assertEqual(len(item.parsed_text), FileParserService.PREVIEW_CHARS)
            self.assertNotIn("TAIL_MARKER", item.parsed_text)
            attachment = SimpleNamespace(**item.model_dump(), storage_path=str(path))
            with patch("app.services.file_parser_service.settings", replace(settings, upload_dir=directory)):
                result = AttachmentContextService().build_context(attachments=[attachment], user_id="u",
                    query="TAIL_MARKER", max_chars=1400, max_tokens=800,
                    count_tokens=TokenizerEstimator().estimate_text_tokens)
        self.assertGreater(result.diagnostics["attachment_chunks_total"], 80)
        self.assertIn("    TAIL_MARKER", result.context_text)
        self.assertLessEqual(len(result.context_text), 1400)
        self.assertGreater(result.details["attachment_chunks"][0]["source_start"], 24_000)

    def test_knowledge_parse_does_not_publish_truncated_markdown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "u" / "document.txt"
            path.parent.mkdir()
            path.write_text("前半内容\n末尾条件", encoding="utf-8")
            config = replace(settings, upload_dir=directory, knowledge_parse_max_chars=6)
            document = SimpleNamespace(id="doc", knowledge_base_id="kb", storage_key="u/document.txt", file_name=path.name)
            with patch("app.services.knowledge_parser_service.settings", config):
                with self.assertRaises(DocumentParseLimitExceeded) as caught:
                    KnowledgeParserService()._parse_local(document=document, user_id="u")
            self.assertEqual(classify_job_error(caught.exception), "document_parse_limit")
            self.assertFalse(list(Path(directory).rglob("*.md")))

    def test_anthropic_reports_length_and_keeps_request_within_output_limit(self):
        provider = ChatProviderService()
        result = []

        def upstream(request):
            result.append(json.loads(request.content))
            data = {"type":"message_delta", "delta":{"stop_reason":reason}, "usage":{"output_tokens":8192}}
            return httpx.Response(200, text=f"data: {json.dumps(data)}\n\n")

        async def collect():
            with patch.object(provider, "_http_client", side_effect=lambda **_: httpx.AsyncClient(
                transport=httpx.MockTransport(upstream)
            )):
                return [event async for event in provider.stream_chat_events(provider_type="anthropic",
                    base_url="https://test.invalid", api_key="test", model_name="model", messages=[], temperature=1,
                    top_p=1, max_tokens=8192, thinking_enabled=True, thinking_budget=12_000)]

        for reason in ("max_tokens", "model_context_window_exceeded"):
            with self.subTest(reason=reason):
                usage, finish = asyncio.run(collect())
                self.assertEqual((usage.type, finish.type, finish.data["finish_reason"]),
                                 ("provider_usage", "provider_finish", "length"))
        self.assertEqual(result[0]["max_tokens"], 8192)
        self.assertLess(result[0]["thinking"]["budget_tokens"], result[0]["max_tokens"])
