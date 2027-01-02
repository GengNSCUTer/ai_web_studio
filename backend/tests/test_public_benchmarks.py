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

    def test_agent_audit_rejects_unverified_pass_or_mismatched_memory(self):
        reports = suite.load_reports()
        for rows, change in ((reports["bfcl"]["rows"], {"gold_match": False}),
                             (reports["memory"]["hybrid"]["rows"], {"mode": "lexical"})):
            with patch.dict(rows[0], change), self.assertRaises(ValueError):
                suite.audit(self.manifests, reports, names=("bfcl", "memory"))

    def test_memory_evidence_and_injection_are_recomputed(self):
        reports = suite.load_reports()
        for field in ("hits", "evidence", "injected"):
            summary = reports["memory"]["hybrid"]["summary"]
            with patch.dict(summary, {field: summary[field] + 1}), self.assertRaisesRegex(ValueError, "汇总不符"):
                suite.audit(self.manifests, reports, names=("memory",))

    def test_agent_entry_rejects_mislabeled_batch_without_loading_other_datasets(self):
        read = suite.read

        def swapped(path):
            self.assertNotIn(path.stem, {"rag", "hotpot", "hotpot_review", "rag_retrieval", "rag_extractive"})
            data = read(path)
            if path.stem == "bfcl_multi_before":
                data["implementation"] = "working_tree"
            return data

        with patch.object(suite, "read", side_effect=swapped), self.assertRaisesRegex(ValueError, "执行版本错配"):
            suite.agent_lines()

    def test_resume_reports_require_distinct_modes_and_complete_outcomes(self):
        read = suite.read
        lines = suite.agent_lines()
        for group, scenes, turns, resumes in (("", 24, 98, 8), ("_holdout", 6, 18, 2)):
            for suffix, mode in (("", "默认"), ("_thinking", "低强度思考")):
                name = f"bfcl_multi{group}_flow_resume{suffix}"
                report = read(suite.EVALS / "results/public" / (name + ".json"))
                for label, key in (("严格判分", "summary"), ("结果诊断（非官方）", "outcome_summary")):
                    counts = report[key]
                    categories = counts["by_category"]
                    self.assertIn(f"  {mode} · {label} · 会话 {counts['passed']}/{scenes}，"
                                  f"交互轮 {counts['passed_turns']}/{turns}，"
                                  f"恢复工具后通过 {categories['miss_func']['resume_passed']}/{resumes}，"
                                  f"补参后通过 {categories['miss_param']['resume_passed']}/{resumes}", lines)
                report.pop("outcome_summary")
                for row in report["rows"]:
                    for score in row["scores"]:
                        score.pop("outcome")
                with patch.object(suite, "read", side_effect=lambda p: report if p.stem == name else read(p)), \
                        self.assertRaisesRegex(ValueError, "诊断"):
                    suite.agent_lines()

    def test_multiturn_rejects_wrong_revision_missing_turn_and_false_success(self):
        from scripts.public_bfcl_report import verify

        manifest = suite.read(suite.EVALS / "public/bfcl_multi.json")
        before = suite.read(suite.EVALS / "results/public/bfcl_multi_before.json")
        row = before["rows"][0]
        turn = next(t for r in before["rows"] for t in r["scores"] if t["flags"])
        for target, changes in ((before, {"revision": "unrelated"}), (before, {"requests": before["requests"] - 1}),
                                (row, {"scores": row["scores"][:-1]}), (row, {"id": before["rows"][1]["id"]}),
                                (turn, {"passed": True})):
            with patch.dict(target, changes), self.assertRaises(ValueError):
                verify(before, manifest)

        independent = suite.read(suite.EVALS / "results/public/bfcl_multi_holdout.json")
        holdout = independent["manifest"]
        run = independent["runs"][0]
        self.assertEqual(verify(run, holdout, holdout_of=manifest)["turns"], 18)
        final = suite.read(suite.EVALS / "results/public/bfcl_multi_holdout_flow.json")
        self.assertEqual(verify(final, holdout, holdout_of=manifest)["turns"], 18)
        with patch.dict(final["diagnostics"], blocked=-1), self.assertRaises(ValueError):
            verify(final, holdout, holdout_of=manifest)
        with self.assertRaises(ValueError):
            verify(run, holdout)
        for target, changes in ((holdout, {"revision": "other"}), (holdout["rows"][0], {"id": row["id"]}),
                                (run, {"requests": 0}), (run, {"rows": run["rows"][::-1]})):
            with patch.dict(target, changes), self.assertRaises(ValueError):
                verify(run, holdout, holdout_of=manifest)

    def test_multi_turn_diagnostics_separate_first_failure_and_later_state(self):
        from scripts.public_bfcl_report import execution_diagnostics

        first = dict(actual=["cd", "cd", "cd"], same_write=["cd"], flags=["state", "tool_error"],
                     passed=False, state_ok=False)
        later = dict(actual=[], same_write=[], flags=["state"], passed=False, state_ok=False)
        rows = [dict(scores=[first, later])]
        self.assertEqual(execution_diagnostics(rows), dict(
            same_write={"cd": 1}, first_flags={"state": 1, "tool_error": 1}, carried=1))
        for invalid in (["cd"] * 3, ["ls"], None):
            with patch.dict(first, same_write=invalid), self.assertRaisesRegex(ValueError, "同参重复写"):
                execution_diagnostics(rows)

    def test_multiturn_step_markers_match_actual_calls_and_retries(self):
        from scripts.public_bfcl_report import verify

        manifest = suite.read(suite.EVALS / "public/bfcl_multi.json")
        report = suite.read(suite.EVALS / "results/public/bfcl_multi_flow_before.json")
        self.assertEqual(verify(report, manifest)["turns"], 98)
        steps = [s for r in report["rows"] for t in r["scores"] for s in t["steps"]]
        events = [e for s in steps for e in s["events"]]
        error = next(e["error"] for e in events if "error" in e)
        retry = next(e for e in events if "repeat_of" in e)
        for target, changes in ((error, {"blocked": error["dependents"] + 1}), (error, {"receipt": 1}),
                                (retry, {"repeat_of": 0}), (retry, {"changed": None}),
                                (steps[0], {"action": "unknown"}), (steps[0], {"events": [{"arguments": {}}]}),
                                (report["diagnostics"], {"retry_changed": 0})):
            with patch.dict(target, changes), self.assertRaises(ValueError):
                verify(report, manifest)

    def test_drift_separates_realignments_and_remaining_bad_turns(self):
        from scripts.public_bfcl_report import drift_diagnostics

        bad = dict(state_ok=False, flags=["state", "missing_call"], expected=["cd"], actual=["cd"],
                   failed=["cd"], passed=False, exact_calls=False)
        stop = dict(bad, flags=["state"], actual=[], failed=[], expected=[], exact_calls=True)
        recovered = dict(bad, actual=["cd", "ls"], failed=[], flags=["extra_call"], state_ok=True)
        rows = [dict(category="miss_func", scores=[bad, stop, recovered, bad]),
                dict(category="base", scores=[bad, bad])]
        result = drift_diagnostics(rows)
        self.assertEqual(result["restored"], {2: 1})
        self.assertEqual(result["unresolved"], {1: 1, 2: 1})
        self.assertEqual(result["onset"]["missing_call"], 3)
        self.assertEqual(result["carried"], dict(read=1, write=1, exact=1, passed=0, miss_func=1, other=2))
        self.assertEqual(result["resumed"], {"miss_func": 1})

    def test_extra_write_errors_are_not_all_errors_in_the_turn(self):
        from scripts.public_bfcl_report import extra_write_diagnostics

        def sample(actual, expected, *flags):
            return dict(actual=actual, expected=expected, flags=["unexpected_write", *flags], state_ok=True,
                        steps=[dict(events=[{"error": {}}, {}])])

        retry = sample(["startEngine", "startEngine"], ["startEngine"])
        # 可能第一次错参、第二次匹配，也可能第一次匹配、第二次多调。
        self.assertEqual(extra_write_diagnostics([dict(scores=[retry])]),
                         dict(failed=0, not_failed=0, uncertain=1, aligned=1))
        mixed = sample(["cd", "touch"], [])
        ambiguous = sample(["cd", "touch"], ["cd", "touch"], "wrong_arguments")
        partial = sample(["cd", "touch"], ["touch"], "wrong_arguments")
        single = sample(["cd", "cd"], ["cd"])
        single["steps"][0]["events"] = [{}, {}]
        self.assertEqual(extra_write_diagnostics([dict(scores=[mixed, ambiguous, partial, single])]),
                         dict(failed=2, not_failed=2, uncertain=2, aligned=4))

    def test_followup_matches_ordered_cases_and_real_cards(self):
        dataset = suite.read(suite.EVALS / "personal_followup_v1.json")
        report = suite.read(suite.EVALS / "results/personal_followup_inbox.json")
        rows = report["rows"]
        counts = suite.audit_followup(dataset, report)
        self.assertEqual(counts["total"], sum(len(track["steps"]) for track in dataset["tracks"]))
        self.assertEqual(counts["notified"], sum(r["inbox_count"] for r in rows))
        hit = next(r for r in rows if r["actual"] == "notify")
        stopped = next(r for r in rows if r["actual"] == "superseded")
        for target, changes in ((report, {"rows": rows[:-1]}), (report, {"dataset": "different"}),
                                (report, {"requests": 0}), (report, {"rows": [rows[1], *rows[1:]]}),
                                (hit, {"inbox_count": 0, "visible_messages": 0}), (hit, {"citations": []}),
                                (hit, {"run_status": "failed"}), (stopped, {"inbox_count": 1, "visible_messages": 1}),
                                (rows[0], {"attempts": [], "proposal": None, "requests": 0,
                                           "input_tokens": 0, "output_tokens": 0})):
            with patch.dict(target, changes), self.assertRaises(ValueError):
                suite.audit_followup(dataset, report)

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
