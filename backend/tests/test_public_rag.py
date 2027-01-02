import json
import math
import unittest
from unittest.mock import patch

from backend.scripts import public_rag as rag


class PublicRagTests(unittest.TestCase):
    def test_manifest_and_budget(self):
        libraries = {str(n): {str(j): dict(paragraphs=33 if n == 0 and j < 2 else 41,
                      questions={f"{n}-{j}-{k}": k for k in range(5)}) for j in range(3)} for n in range(4)}
        manifest = dict(url=rag.DATA_URL, libraries=libraries)
        self.assertEqual(rag.validate_manifest(manifest), libraries)
        with self.assertRaises(ValueError):
            rag.validate_manifest(dict(manifest, url="https://example.invalid"))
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
        libraries["0"]["0"]["paragraphs"] += rag.BATCH
        with self.assertRaises(ValueError):
            rag.validate_manifest(manifest)
        libraries["0"]["0"]["paragraphs"] -= rag.BATCH
        libraries["0"]["0"]["questions"] = libraries["1"]["1"]["questions"]
        with self.assertRaises(ValueError):
            rag.validate_manifest(manifest)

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
    def test_short_answer_uses_structured_citations_only(self):
        from backend.scripts import public_rag_answer as answer
        dataset = {"data": [{"paragraphs": [{"qas": [{"id": "q", "answers": [{"text": "private"}]}]}]}]}
        retrieval = {"rows": [dict(id="q", target="doc/0", domain="area",
                                   top5=[dict(ref="doc/0", label="[KB1]", truncated=False)])]}
        prepared = ({"area": {"doc": "原文"}}, [("area", "q", "doc/0", "问题")])
        with patch.object(answer, "LIMIT", 1), patch.object(rag, "prepare", return_value=prepared):
            messages = answer.prepare(dataset, retrieval, None, {})[0][3]
        self.assertTrue(messages[0]["content"].endswith(answer.INSTRUCTION))
        self.assertIn("Fill citations first", messages[0]["content"])
        self.assertNotIn("每个事实性结论后都要引用", messages[0]["content"])
        self.assertNotIn("private", str(messages))
        self.assertIn("[KB1]", messages[1]["content"])

    def test_normalization_and_alternatives(self):
        from backend.scripts.public_rag_answer import scores
        self.assertEqual(scores("The Blue!", ["green", "blue"]), (1, 1.))
        self.assertEqual(scores("red red", ["red blue"]), (0, .5))

    def test_answer_boundaries_and_cited_text_are_independent(self):
        from backend.scripts.public_rag_answer import score

        sources = [dict(label="KB1", chunk_id="A/1", content="Blue River"),
                   dict(label="KB2", chunk_id="B/1", content="along the Blue River valley")]
        for answer, category, copied in [
            ("", "empty", False), ("Blue River", "exact", True),
            ("along the Blue River valley", "extra_context", True),
            ("Blue wide River", "partial_overlap", False), ("Blueberry", "no_overlap", False),
        ]:
            with self.subTest(answer=answer):
                raw = json.dumps(dict(answer=answer, citations=["KB2"]))
                row = score(raw, "A/1", sources, ["Blue River", "River Blue"])
                self.assertEqual(row["answer_match"], category)
                self.assertEqual(row["verbatim_in_cited"], copied)
                self.assertFalse(row["gold_cited"])
        row = score('{"answer":"valley","citations":["KB1"]}', "A/1", sources, ["valley"])
        self.assertTrue(row["gold_cited"])
        self.assertFalse(row["verbatim_in_cited"])

    def test_answer_summary_counts_boundaries_without_raw_text(self):
        from backend.scripts.public_rag_answer import summarize_attempt, summary

        rows = []
        for text in ["the harbor", "the harbor nearby", ""]:
            row = summarize_attempt(json.dumps(dict(answer=text, citations=["KB1"])), "A/1",
                                    [dict(label="KB1", chunk_id="A/1", content="the harbor nearby")],
                                    ["harbor"], "stop", dict(input_tokens=12, output_tokens=10))
            rows.append(dict(row, ms=1))
        report = summary(rows)
        self.assertEqual(report["answer_matches"], {"exact": 1, "extra_context": 1, "empty": 1})
        self.assertEqual(report["verbatim_in_cited"], 2)
        self.assertEqual(report["strict_success"], 1 / 3)
        self.assertNotIn("harbor", json.dumps(rows))
        for row in rows:
            del row["answer_match"], row["verbatim_in_cited"]
        self.assertNotIn("answer_matches", summary(rows))
        self.assertNotIn("verbatim_in_cited", summary(rows))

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
            with patch("sys.argv", ["probe", "--mock", str(folder / "public-rag-pinned.json"),
                                    "--manifest", str(folder / "missing"), "--retrieval", str(report)]), \
                    patch.object(answer.logging, "disable"), self.assertRaisesRegex(ValueError, "需要真实检索报告"):
                answer.main()
