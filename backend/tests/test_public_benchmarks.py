"""仅用仓库内的清单、脱敏报告和合成小样本核对统一入口。"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import public_benchmarks as suite


class PublicBenchmarksTest(unittest.TestCase):
    def setUp(self):
        self.manifests = {k: suite.read(suite.EVALS / f"public/{k}.json") for k in suite.GROUPS}
        self.reports = suite.load_reports(previous=True)

    def test_offline_totals(self):
        lines = suite.audit(self.manifests, self.reports)
        self.assertEqual(sum("总计" in line for line in lines), 6)
        self.assertEqual(sum(len(suite.specs(k, m)) for k, m in self.manifests.items()), 300)

    def test_latest_reports_match_the_same_manifest_and_reject_missing_rows(self):
        latest = suite.load_reports()
        self.assertEqual(len(suite.audit(self.manifests, latest)), len(suite.audit(self.manifests, self.reports)))
        latest["rag_answer"]["rows"].pop()
        with self.assertRaisesRegex(ValueError, "缺题"):
            suite.audit(self.manifests, latest)

    def test_report_groups_never_fall_back_to_another_batch(self):
        with patch.object(suite, "read", side_effect=lambda path: path.stem):
            current = suite.load_reports()
            previous = suite.load_reports(previous=True)
        self.assertEqual(set(current), set(previous))
        self.assertTrue(set(current.values()).isdisjoint(previous.values()))
        self.assertEqual(set(previous.values()), {*suite.GROUPS, "rag_answer"})

    def test_missing_duplicate_and_mismatch(self):
        for name, rows, field, value in [
            ("bfcl", self.reports["bfcl"]["rows"], "result", "not_run"),
            ("bfcl", self.manifests["bfcl"]["rows"], "category", "multiple"),
            ("memory", self.reports["memory"]["hybrid"]["rows"], "id", "extra"),
            ("hotpot", self.reports["hotpot"]["rows"], "fault", True),
            ("rag", self.reports["rag"]["rows"], "target", "other/0"),
            ("rag_answer", self.reports["rag_answer"]["rows"], "domain", "other"),
        ]:
            with self.subTest(name=name), patch.dict(rows[0], {field: value}), self.assertRaises(ValueError):
                suite.audit(self.manifests, self.reports)
        rows = self.reports["memory"]["lexical"]["rows"]
        rows.pop()
        with self.assertRaisesRegex(ValueError, "缺题"):
            suite.audit(self.manifests, self.reports)
        rows.append(rows[0])
        with self.assertRaisesRegex(ValueError, "重复"):
            suite.audit(self.manifests, self.reports)

    def test_wrong_summary(self):
        self.reports["rag_answer"]["overall"]["questions"] -= 1
        with self.assertRaisesRegex(ValueError, "报告汇总"):
            suite.audit(self.manifests, self.reports)

    def test_export_uses_only_public_inputs(self):
        from scripts import public_bfcl, public_memory

        manifests = self.manifests
        for name in ("bfcl", "hotpot", "memory"):
            manifests[name]["rows"] = manifests[name]["rows"][:1]
        manifests["rag"]["libraries"] = {"history": {"Book": {"paragraphs": 1, "questions": {"r": 0}}}}
        groups = {name: {suite.group(name, manifests[name]["rows"][0]): 1}
                  for name in ("bfcl", "hotpot", "memory")}
        groups["rag"] = {"history": 1}
        b, h, m = (manifests[name]["rows"][0] for name in ("bfcl", "hotpot", "memory"))
        item = {"question": [[{"role": "user", "content": "Pick"}]], "function": [
            {"name": "pick", "description": "Select", "parameters": {"type": "dict", "properties": {}}}]}
        memory = dict(question_id=m["id"], question="When?", answer="GOLD", haystack_dates=["2026/01/01 (Thu) 09:00"],
                      haystack_sessions=[[dict(role="user", content="today", has_answer=True)]])
        hotpot = dict(id=h["id"], type=h["kind"], question="Where?", answer="GOLD",
                      context=dict(title=list("abcdefghij"), sentences=[["text"]] * 10),
                      supporting_facts=dict(title=["a", "b"], sent_id=[0, 0]))
        qa = dict(id="r", question="What?", answers=[dict(text="GOLD")])
        rag = dict(version="1.1", data=[dict(title="Book", paragraphs=[dict(context="story", qas=[qa])])])
        with (tempfile.TemporaryDirectory() as temp, patch.object(suite, "GROUPS", groups),
              patch.object(suite, "read", side_effect=[{h["id"]: hotpot}, [], rag]),
              patch.object(public_bfcl, "sample", return_value=(manifests["bfcl"], [(b, item, ["GOLD"])])),
              patch.object(public_memory, "sample", return_value=(manifests["memory"], [memory])),
              patch.object(public_memory.random.Random, "sample", return_value=[])):
            base = Path(temp)
            suite.materialize(manifests, base)
            for name in groups:
                questions = (base / name / "questions.jsonl").read_text()
                gold = (base / name / "gold.jsonl").read_text()
                self.assertNotIn("GOLD", questions)
                self.assertNotIn("has_answer", questions)
                if name == "hotpot":
                    self.assertNotIn("fault", json.loads(questions))
                    self.assertTrue(json.loads(questions)["files"][0]["file_name"].endswith(".md"))
                self.assertIn("GOLD", gold)
                self.assertEqual(json.loads(questions)["id"], json.loads(gold)["id"])
            self.assertNotIn("GOLD", (base / "rag/corpus.jsonl").read_text())
