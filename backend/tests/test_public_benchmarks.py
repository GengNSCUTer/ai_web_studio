"""统一清单只读题本和指定报告。所有报告夹具均在本地构造。"""

from collections import Counter
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import public_benchmarks as suite
from scripts import public_results as results
from scripts.evaluate_followup import replay, score


class PublicBenchmarksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows, cls.data = suite.catalog()

    def test_unique_samples_and_public_export(self):
        self.assertEqual(len(suite.index(self.rows)), 400)
        self.assertEqual(Counter(r["split"] for r in self.rows), dict(dev=318, test=82))
        self.assertEqual(Counter(r["cohort"] for r in self.rows), dict(original=300, added=100))
        for row in self.rows:
            self.assertEqual(set(row), {"group", "id", "cohort", "split", "title", "category",
                                        "source", "source_id", "runner", "score", "entry"})
            self.assertNotIn("{", row["runner"] + row["score"])
            if row["group"] == "personal" and row["split"] == "test":
                self.assertIn("--strategy A", row["entry"])
        with self.assertRaises(ValueError):
            suite.index(self.rows + [self.rows[0]])

    def test_wrong_origin_quota_and_personal_clock_rejected(self):
        for group in ("memory", "bfcl"):
            data = self.data[group]
            with self.assertRaises(ValueError):
                suite.public_rows(group, dict(data, revision="other"))
            with self.assertRaises(ValueError):
                suite.public_rows(group, dict(data, rows=data["rows"][:-1]))
        original = suite.read

        def changed(path):
            data = original(path)
            if path.name == suite.PERSONAL["dev"]:
                steps = data["tracks"][0]["steps"]
                steps[1]["at"] = steps[0]["at"]
            return data

        with patch.object(suite, "read", changed), self.assertRaises(ValueError):
            suite.catalog()

    def test_standard_library_cli_filters_and_never_overwrites(self):
        def cli(*args):
            return subprocess.run([sys.executable, "-S", suite.__file__, *args],
                                  text=True, capture_output=True, timeout=20)

        with tempfile.TemporaryDirectory() as temp:
            csv_path, json_path = Path(temp) / "all.csv", Path(temp) / "one.json"
            self.assertEqual(cli("--agent", "--export", csv_path).returncode, 0)
            with csv_path.open(encoding="utf-8-sig", newline="") as stream:
                self.assertEqual(list(csv.DictReader(stream)), self.rows)
            self.assertNotEqual(cli("--export", csv_path).returncode, 0)
            one = self.rows[-1]
            result = cli("--group", one["group"], "--split", one["split"], "--id", one["id"], "--export", json_path)
            self.assertIn(one["entry"], result.stdout)
            self.assertEqual(json.loads(json_path.read_text()), [one])
            self.assertNotEqual(cli("--id", "nonexistent").returncode, 0)
            self.assertNotEqual(cli("--result", f"workflows={json_path}").returncode, 0)
            self.assertNotEqual(cli("--previous").returncode, 0)

    def test_workspace_validation_and_skips_are_not_passes(self):
        data = self.data["workspace"]
        rows = [dict(id=r["id"], category=r["category"], runner=r["runner"], status="skipped") for r in data["cases"]]
        report = dict(dataset=data["name"], dataset_version=data["version"], cases=rows, status="validated_only")
        with self.assertRaises(ValueError):
            results.workspace(data, report)
        report.update(status="executed_results")
        self.assertIn("0/100", results.workspace(data, report)[0])
        rows.pop()
        with self.assertRaises(ValueError):
            results.workspace(data, report)

    def test_auto_requires_suite_name_version_actual_execution_and_all_checks(self):
        data = self.data["auto"]
        checks = dict.fromkeys(("provider", "planning", "history", "recovery", "reads", "scope", "completion",
                                "retrieval", "evidence", "review", "delivery", "citations", "answer"), True)
        rows = [dict(task=r["id"], requests=0, simulated_requests=3, calls=[dict(stage=s) for s in ("plan", "answer", "review")],
                     stage_counts=dict(plan=1, answer=1, review=1), diagnostics=dict(review="passed"), passed=True,
                     failures=[], checks=checks) for r in data["cases"] if r["suite"] == "known"]
        report = dict(dataset="auto", dataset_version=1, mode="offline", suite="known", total=6, passed=6,
                      requests=0, simulated_requests=18, rows=rows, model="deepseek-flash", thinking=False)
        self.assertIn("离线模拟", results.auto(data, report)[0])
        for changes in (dict(dataset="other"), dict(dataset_version=True), dict(dataset_version=2),
                        dict(mode="deepseek"), dict(suite="recovery"), dict(rows=rows[:-1])):
            with self.assertRaises(ValueError):
                results.auto(data, dict(report, **changes))
        rows[0]["diagnostics"]["review"] = "unsupported"
        with self.assertRaises(ValueError):
            results.auto(data, report)
        rows[0]["diagnostics"]["review"] = "passed"
        del report["dataset_version"]
        with self.assertRaises(ValueError):
            results.auto(data, report)
        checks["delivery"] = False
        with self.assertRaises(ValueError):
            results.auto(data, dict(report, dataset_version=1))

    def test_bfcl_no_call_and_schema_checked_per_row(self):
        data = self.data["bfcl"]
        rows = []
        for r in data["rows"]:
            abstain = r["category"] == "irrelevance"
            rows.append(dict(r, result="pass", calls=0 if abstain else 1, action="finish" if abstain else "call",
                             gold_match=True, schema_invalid=False,
                             usage=dict(input_tokens=2, output_tokens=1, cached_input_tokens=None)))
        report = dict(rows=rows, sample_version=2, benchmark=data["version"], revision=data["revision"], total=80, passed=80,
                      scope="auto_first_decision_independent_score", requests=80, model="deepseek-flash", max_tokens=1024,
                      usage=dict(input_tokens=160, output_tokens=80, cached_input_tokens=None),
                      by_category={k: dict(total=16, passed=16, requests=16) for k in suite.BFCL})
        self.assertIn("80/80", results.bfcl(data, report)[0])
        legacy = dict(report, rows=rows[:30], total=30, passed=30, requests=30,
                      usage=dict(input_tokens=60, output_tokens=30, cached_input_tokens=None),
                      by_category={k: dict(total=6, passed=6, requests=6) for k in suite.BFCL})
        with self.assertRaises(ValueError):
            results.bfcl(data, legacy)
        del legacy["sample_version"]
        self.assertIn("历史原题", results.bfcl(data, legacy)[0])
        for row in [next(r for r in rows if r["calls"]), next(r for r in rows if not r["calls"])]:
            row["calls"] ^= 1
            with self.assertRaises(ValueError):
                results.bfcl(data, report)
            row["calls"] ^= 1
        rows[0]["result"] = "not_run"
        with self.assertRaises(ValueError):
            results.bfcl(data, report)

    def test_memory_recomputes_injected_evidence_and_totals(self):
        data = self.data["memory"]
        rows = [dict(r, evidence=2, hits=1, injected=1, memories=5, mode="lexical", fallback=None) for r in data["rows"]]
        view = dict(rows=rows, summary=results.memory_metrics(rows), by_category={
            k: results.memory_metrics([r for r in rows if r["category"] == k]) for k in suite.MEMORY})
        report = dict(sample_version=2, benchmark="LongMemEval-cleaned", revision=data["revision"], scope="oracle_user_turn_retrieval",
                      distractors_per_case=20, max_chars=4000, requests=0, lexical=view)
        self.assertIn("0/60", results.memory(data, report)[0])
        rows[0]["injected"] = 0
        with self.assertRaises(ValueError):
            results.memory(data, report)
        rows[0]["injected"] = 1
        view["summary"]["full"] = 40
        with self.assertRaises(ValueError):
            results.memory(data, report)

    def test_personal_offline_recomputed_including_transfer(self):
        data = self.data["personal"]
        for split, dataset in data.items():
            rows = replay(dataset, "A")
            report = dict(rows=rows, dataset=dataset["name"], mode="offline", counts={"A": score(rows)})
            self.assertIn(split, results.personal(data, report)[0])
            rows.pop()
            with self.assertRaises(ValueError):
                results.personal(data, report)
