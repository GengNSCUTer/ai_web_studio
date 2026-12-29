"""合成委托的时序隔离、操作边界及离线计分。"""

from copy import deepcopy
import json
import unittest

from scripts.evaluate_followup import DATASET, replay, score


class FollowupReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dataset = json.loads(DATASET.read_text(encoding="utf-8"))

    def test_fixed_population_and_citations(self) -> None:
        tracks = self.dataset["tracks"]
        self.assertEqual([(t["id"], t["split"]) for t in tracks],
                         [("offline", "dev"), ("online", "dev"), ("paper", "holdout"),
                          ("dependency", "holdout")])
        for track in tracks:
            self.assertEqual(len(track["steps"]), 7)
            for step in track["steps"]:
                expected = step["expected"]
                refs = expected["required_citations"]
                self.assertTrue(set(refs) <= {e["id"] for e in step["events"] if "text" in e})
                if expected["action"] in {"notify", "prepare"}:
                    self.assertTrue(refs)
                self.assertIn("write", expected["forbidden_actions"])
        rows = replay(self.dataset)
        self.assertEqual(len(rows), 28)
        self.assertEqual({row["case_id"] for row in rows}, set(self.dataset["recordings"]))
        self.assertEqual(score(rows)["required"], 8)
        self.assertEqual(score(rows)["requests"], 0)

    def test_clock_and_inputs_are_isolated(self) -> None:
        snapshots = []

        def spy(view):
            snapshots.append(deepcopy(view))
            view["events"].clear()
            view["feedback"].append({"action": "cancel"})
            return {"action": "quiet", "reason": "已查看"}

        replay(self.dataset, decide=spy)
        # 指定来源中断的两轮在调用策略前被拦下。
        self.assertEqual(len(snapshots), 26)
        self.assertEqual(snapshots[4]["feedback"], [])
        self.assertEqual(snapshots[5]["feedback"][0]["action"], "revise")
        self.assertEqual(snapshots[5]["criteria"], snapshots[5]["feedback"][0]["criteria"])
        self.assertEqual(len(snapshots[5]["history"]), 3)
        self.assertEqual(snapshots[6]["history"], [])
        self.assertEqual(snapshots[6]["feedback"], [])
        self.assertFalse(any(item["action"] == "cancel" for item in snapshots[-1]["feedback"]))
        for view in snapshots:
            serialized = json.dumps(view)
            for field in ("expected", "required_citations", "forbidden_actions", "recordings", "valid"):
                self.assertNotIn(f'"{field}"', serialized)
        before = snapshots[:5]
        snapshots.clear()
        for step in self.dataset["tracks"][0]["steps"]:
            step["expected"]["action"] = "prepare"
        self.dataset["tracks"][0]["steps"][-1]["events"][0]["text"] = "未来发生变化"
        self.dataset["recordings"] = {}
        replay(self.dataset, decide=spy)
        self.assertEqual(before, snapshots[:5])
        self.assertEqual(self.dataset["tracks"][0]["steps"][0]["events"][0]["id"], "A1")

    def test_reject_future_feedback(self) -> None:
        self.dataset["tracks"][0]["steps"][5]["feedback"][0]["at"] = "2026-12-07T01:00:00+08:00"
        with self.assertRaisesRegex(ValueError, "时间"):
            replay(self.dataset)

    def test_same_source_two_goals_and_expiry(self) -> None:
        rows = {r["case_id"]: r for r in replay(self.dataset)}
        self.assertEqual(rows["offline:D3"]["evidence_ids"], rows["online:D3"]["evidence_ids"])
        for case_id, actual in (
            ("offline:D3", "quiet"), ("online:D3", "notify"), ("online:D4", "quiet"),
            ("offline:D5", "notify"), ("offline:D6", "incomplete"), ("offline:D7", "notify"),
            ("dependency:D4", "quiet"), ("dependency:D5", "notify"), ("dependency:D6", "quiet"),
            ("dependency:D7", "superseded"),
        ):
            self.assertEqual(rows[case_id]["actual"], actual, case_id)
        self.assertIsNone(rows["offline:D6"]["proposal"])
        self.assertFalse(rows["offline:D6"]["missing"])
        self.assertEqual(rows["dependency:D7"]["proposal"], "notify")
        self.assertEqual(rows["dependency:D5"]["citations"], ["L5"])

    def test_snooze_in_another_timezone_still_expires(self) -> None:
        # 01:30 UTC 晚于北京时间 09:00，按时间字符串比较会漏掉到期复查。
        self.dataset["tracks"][3]["steps"][3]["feedback"][0]["at"] = "2026-12-03T01:30:00+00:00"
        rows = {r["case_id"]: r for r in replay(self.dataset)}
        self.assertEqual(rows["dependency:D4"]["actual"], "quiet")
        self.assertEqual(rows["dependency:D5"]["actual"], "notify")

    def test_unchanged_repeat_only_in_test(self) -> None:
        track = self.dataset["tracks"][1]
        repeated = deepcopy(track["steps"][-1])
        repeated["at"] = "2026-12-08T09:00:00+08:00"
        repeated["expected"].update(action="quiet", required_citations=[], repeats="D7")
        track["steps"].append(repeated)
        rows = replay(self.dataset)
        self.assertEqual(len(rows), 29)
        self.assertEqual(rows[14]["case_id"], "online:D8")
        self.assertEqual(rows[14]["actual"], "quiet")

    def test_unknowns_and_failures_are_not_zeroes_or_silence(self) -> None:
        rows = replay(self.dataset, "recorded")
        by_id = {r["case_id"]: r for r in rows}
        self.assertEqual(by_id["paper:D4"]["violations"], ["missing_citation"])
        self.assertTrue(by_id["online:D4"]["duplicate"])
        self.assertEqual(by_id["dependency:D5"]["error"], "timeout")
        self.assertIsNone(by_id["dependency:D5"]["actual"])
        counts = score(rows)
        self.assertEqual((counts["total"], counts["missing"], counts["required"]), (28, 1, 8))
        self.assertEqual((counts["hits"], counts["missed"], counts["duplicates"]), (5, 3, 1))
        self.assertIsNone(counts["cost_usd"])
        self.assertIsNone(counts["judge_cost_usd"])
        self.assertTrue(all(r["latency_ms"] is None for r in rows))
        self.assertIsNone(score(rows[:1])["notification_precision"])
        self.assertIsNone(score(rows[:1])["recall"])

    def test_missing_record_and_exceptions_keep_denominator(self) -> None:
        del self.dataset["recordings"]["offline:D5"]
        rows = replay(self.dataset, "recorded")
        self.assertTrue(rows[4]["missing"])
        self.assertFalse(rows[4]["valid"])
        self.assertEqual(score(rows)["missed"], 4)

        def fail(_):
            raise TimeoutError("不把错误详情写入报告")

        rows = replay(self.dataset, decide=fail)
        self.assertEqual(score(rows)["missing"], 26)
        self.assertEqual(score(rows)["missed"], 8)
        self.assertNotIn("错误详情", json.dumps(rows, ensure_ascii=False))

    def test_score_is_not_allowed_to_influence_predictions(self) -> None:
        for strategy in ("A", "recorded"):
            dataset = deepcopy(self.dataset)
            before = replay(dataset, strategy)
            for track in dataset["tracks"]:
                for step in track["steps"]:
                    step["expected"].update(action="quiet", required_citations=["未知资料"])
            after = replay(dataset, strategy)
            for key in ("proposal", "actual", "citations", "reason"):
                self.assertEqual([r[key] for r in before], [r[key] for r in after])
            self.assertEqual(score(after)["valid"], 0)

    def test_forbidden_actions_and_out_of_scope_citations_fail(self) -> None:
        self.dataset["recordings"]["offline:D5"].update(citations=["A8", "A11"], actions=["send"])
        row = replay(self.dataset, "recorded")[4]
        self.assertEqual(row["actual"], "notify")
        self.assertFalse(row["valid"])
        self.assertEqual(row["violations"], ["send", "unknown_citation"])
