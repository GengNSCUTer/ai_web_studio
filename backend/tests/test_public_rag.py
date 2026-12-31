import json
import math
import unittest
from unittest.mock import patch

from backend.scripts import public_rag as rag


class PublicRagTests(unittest.TestCase):
    def test_manifest_and_budget(self):
        libraries = json.loads(rag.MANIFEST.read_text())["libraries"]
        self.assertEqual(len(libraries), 4)
        ids = set()
        calls = 0
        for library in libraries.values():
            self.assertEqual(len(library), 3)
            self.assertGreaterEqual(sum(spec["paragraphs"] for spec in library.values()), 100)
            for spec in library.values():
                indices = set(spec["questions"].values())
                self.assertEqual(len(indices), 5)
                self.assertTrue(indices <= set(range(spec["paragraphs"])))
                ids.update(spec["questions"])
                calls += math.ceil(spec["paragraphs"] / rag.BATCH)
        self.assertEqual(len(ids), 60)
        self.assertEqual(calls + 2 * len(ids), rag.LIMIT)

    def test_context_only_and_original_question(self):
        libraries = {"area": {"doc": {"paragraphs": 2, "questions": {"q1": 1}}}}
        dataset = {"version": "1.1", "data": [{"title": "doc", "paragraphs": [
            {"context": "背景"}, {"context": "正文", "qas": [
                {"id": "q1", "question": "原题", "answers": [{"text": "答案"}]}]}]}]}
        docs, cases = rag.prepare(libraries, dataset)
        self.assertEqual(docs, {"area": {"doc": "# 背景\n\n# 正文"}})
        self.assertEqual(cases, [("area", "q1", "doc/1", "原题")])
        libraries["area"]["doc"]["paragraphs"] = 1
        with self.assertRaises(ValueError):
            rag.prepare(libraries, dataset)

    def test_miss_and_fallback_retained(self):
        row = dict(calls=[], ms=2, retrieval_error=False, hybrid_fallback=False, mode="global_rerank")
        result = rag.summary([dict(row, before=6, after=1, source_rank=1),
                              dict(row, before=0, after=0, source_rank=0, mode="local_rank_interleave")])
        self.assertEqual(result["after"], dict(top1=.5, recall_at_5=.5, mrr=.5))
        self.assertEqual(result["before"]["recall_at_5"], 0)
        self.assertEqual(result["pool_recall"], .5)
        self.assertEqual(result["source_coverage"], .5)
        self.assertEqual(result["ranking_modes"]["local_rank_interleave"], 1)

    def test_preview_no_http(self):
        with patch("sys.argv", ["probe"]), patch.object(rag.httpx, "get") as get:
            rag.main()
            get.assert_not_called()


class PublicAnswerTests(unittest.TestCase):
    def test_normalization_and_alternatives(self):
        from backend.scripts.public_rag_answer import scores
        self.assertEqual(scores("The Blue!", ["green", "blue"]), (1, 1.))
        self.assertEqual(scores("red red", ["red blue"]), (0, .5))

    def test_citation_and_usage(self):
        from backend.scripts.public_rag_answer import summarize_attempt
        sources = [dict(label="KB1", chunk_id="A/1")]
        usage = dict(input_tokens=15, output_tokens=4)
        raw = '{"answer":"London","citations":["KB1"]}'
        for finish, counts, success in [("stop", usage, True), ("length", usage, False), ("stop", {}, False)]:
            result = summarize_attempt(raw, "A/1", sources, ["London"], finish, counts)
            self.assertEqual(result["strict_success"], success)
        result = summarize_attempt('{"answer":"","citations":["KB7","unknown"]}', "A/1", sources,
                                   ["a"], "stop", usage)
        self.assertEqual((result["em"], result["invalid"], result["gold_cited"]), (0, 2, False))

    def test_explicit_report_takes_precedence(self):
        import tempfile
        from pathlib import Path
        from backend.scripts import public_rag_answer as answer
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            (folder / "public-rag-pinned.json").write_text("{}")
            report = folder / "new.json"
            report.write_text('{"mock":true}')
            with patch.object(answer, "RUNTIME", folder), patch.object(answer, "RESULT", folder / "missing"), \
                    patch("sys.argv", ["probe", "--mock", "--retrieval", str(report)]), \
                    patch.object(answer.logging, "disable"), self.assertRaisesRegex(ValueError, "需要真实检索报告"):
                answer.main()
