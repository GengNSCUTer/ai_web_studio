import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from backend.scripts import run_rag_siliconflow as probe


class RankingTests(unittest.TestCase):
    def test_miss_counts_as_zero(self):
        rows = [{"target": "A0", "vector": ["A0"], "hybrid": [], "rerank": ["B0", "A0"]},
                {"target": "C0", "vector": ["A0"], "hybrid": ["C0"], "rerank": ["C0"]}]
        scores = probe.metrics(rows)
        self.assertEqual(scores["vector"]["mrr"], .5)
        self.assertEqual(scores["rerank"], {"top1": .5, "recall_at_3": 1, "mrr": .75})

    def test_preview_and_missing_key_never_run(self):
        with patch.object(probe, "run") as run, patch.dict(probe.os.environ, {}, clear=True), \
                patch("sys.argv", ["probe"]) as argv, redirect_stdout(io.StringIO()):
            probe.main()
            argv.append("--live")
            with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                probe.main()
            run.assert_not_called()

    def test_labels_match_actual_chunks(self):
        from app.services.knowledge_index_service import KnowledgeChunker
        labels = set()
        for name, passages in probe.LIBRARIES.items():
            texts = ["# " + p for p in passages]
            chunks = KnowledgeChunker().split(markdown="\n\n".join(texts), chunk_size=1000, chunk_overlap=150)
            self.assertEqual([chunk.content for chunk in chunks], texts)
            labels.update(name + str(chunk.chunk_index) for chunk in chunks)
        targets = {target for target, _ in probe.QUESTIONS}
        self.assertEqual(len(targets), len(probe.QUESTIONS))
        self.assertTrue(targets <= labels)


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_mock_blocks_other_hosts_and_extra_calls(self):
        meter = probe.Requests(mock=True)
        data = {"model": probe.MODELS["rerank"], "documents": ["a", "b"], "top_n": 2}
        async with meter.client() as client:
            with self.assertRaises(RuntimeError):
                await client.post("https://other.invalid/rerank", json=data)
            await client.post(probe.URL + "/rerank", json=data)
            self.assertEqual(len(meter.calls), 1)
            self.assertNotIn("documents", json.dumps(meter.calls))
            with patch.object(probe, "LIMIT", 1), self.assertRaises(RuntimeError):
                await client.post(probe.URL + "/rerank", json=data)

    async def test_partial_rerank_is_failure(self):
        with self.assertRaises(ValueError):
            async with probe.Requests(mock=True).client() as client:
                await client.post(probe.URL + "/rerank", json={
                    "model": probe.MODELS["rerank"], "documents": ["a", "b"], "top_n": 1})
