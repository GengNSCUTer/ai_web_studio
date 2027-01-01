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

    def test_notification_without_a_visible_card_gets_no_credit(self):
        from scripts.evaluate_followup import _score_case

        expected = dict(action="notify", required_citations=["E"], forbidden_actions=[])
        result = dict(actual="notify", proposal="notify", citations=["E"], inbox_count=0)
        row = _score_case(expected, result, [dict(id="E", text="发布")], set())
        self.assertFalse(row["valid"])
        self.assertEqual(row["violations"], ["inbox_mismatch"])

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


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.dataset = json.loads(DATASET.read_text(encoding="utf-8"))

    def test_worker_and_heartbeat_sessions_do_not_share_uncommitted_writes(self):
        from concurrent.futures import ThreadPoolExecutor
        from sqlalchemy import select
        from scripts.followup_experiment import MAX_TOKENS, OWNER, UserSetting, isolated_workspace

        settings = select(UserSetting).where(UserSetting.user_id == OWNER)

        def read():
            with sessions() as db:
                return db.scalar(settings).max_tokens

        with isolated_workspace() as sessions, ThreadPoolExecutor(1) as pool:
            with sessions.begin() as db:
                db.scalar(settings).max_tokens = 99
                db.flush()
                self.assertEqual(pool.submit(read).result(), MAX_TOKENS)
            self.assertEqual(read(), 99)

    def test_simulated_worker_arms_share_visible_inputs_and_keep_every_case(self):
        from unittest.mock import patch
        from scripts.followup_experiment import experiment, fixture_answer

        ordinary, continuous = [], []

        def observe(messages):
            payload = json.loads(messages[1]["content"])
            self.assertNotIn("expected", str(messages))
            self.assertNotIn("required_citations", str(messages))
            self.assertNotIn("recordings", str(messages))
            if "documents" in payload:
                self.assertEqual(payload["documents"][0]["name"], "T1")
                self.assertNotIn("recent", payload)
                ordinary.append((payload["documents"][0]["parsed_text"], payload["goal"]))
            else:
                self.assertEqual(payload["sources"][0]["label"], "T1")
                continuous.append((payload["sources"][0]["text"], payload["criteria"], payload["prior_decision"]))
            return fixture_answer(messages)

        with patch("scripts.followup_experiment.fixture_answer", side_effect=observe), \
                patch("scripts.followup_experiment.ChatProviderService.stream_chat_events") as live:
            result = experiment(self.dataset, live=False, rounds=1)
        live.assert_not_called()
        self.assertEqual(len(result["rows"]), 84)
        self.assertEqual(len(ordinary), 26)
        self.assertEqual(len(continuous), 26)
        for (body, goal), (same_body, criteria, prior) in zip(ordinary, continuous, strict=True):
            self.assertEqual(body, same_body)
            self.assertIn(criteria, goal)
            self.assertIn(prior, goal)
        for arm in "ABC":
            rows = [row for row in result["rows"] if row["strategy"] == arm]
            self.assertEqual(len(rows), 28)
            self.assertEqual(sum(row["expected"] == "notify" for row in rows), 8)
            self.assertEqual(sum(row["requests"] for row in rows), 0 if arm == "A" else 26)
            self.assertEqual(sum(row["input_complete"] for row in rows), 26)
            self.assertEqual(sum(row["missing"] for row in rows), 2 if arm == "B" else 0)
            self.assertTrue(all(row["cost_usd"] is None and row["latency_ms"] is None for row in rows))
            if arm == "B":
                self.assertEqual(sum(row["visible_messages"] for row in rows), 26)
            if arm == "C":
                self.assertEqual((rows[-1]["proposal"], rows[-1]["actual"]), ("notify", "superseded"))
                self.assertEqual(rows[-1]["inbox_count"], 0)
                self.assertEqual(rows[6]["inbox_count"], 1)
                counts = score(rows)
                self.assertEqual(counts["inbox_mismatches"], 0)
                self.assertEqual(counts["superseded_correct"], counts["superseded_required"])
                self.assertLess(counts["quiet_correct"], counts["quiet_required"])
                self.assertEqual(rows[6]["actual"], "notify")
                self.assertIn("cancel", rows[6]["feedback_applied"])
            if arm in ("B", "C"):
                self.assertIn("已到期", rows[-3]["criteria"])
                self.assertIn("用户已处理 4.2", rows[-2]["criteria"])
                self.assertNotIn("已到期", rows[-2]["criteria"])

    def test_unavailable_or_stale_feedback_never_creates_synthetic_notifications(self):
        from unittest.mock import patch
        from scripts.followup_experiment import experiment, fixture_answer

        self.dataset["tracks"] = self.dataset["tracks"][-1:]

        def quiet_on_expiry(messages):
            if "已到期" in messages[1]["content"] or "仍处于暂缓期" in messages[1]["content"]:
                return json.dumps({"action": "quiet", "reason": "没有提出建议", "events": []})
            return fixture_answer(messages)

        with patch("scripts.followup_experiment.fixture_answer", side_effect=quiet_on_expiry):
            result = experiment(self.dataset, live=False, rounds=1)
        rows = [row for row in result["rows"] if row["strategy"] == "C"]
        self.assertEqual(rows[4]["actual"], "quiet")
        self.assertEqual(rows[5]["feedback_applied"], ["condition_only"])
        self.assertEqual(rows[5]["feedback_unapplied"], ["handled"])
        self.assertIn("用户已处理 4.2", rows[5]["criteria"])
        self.assertNotIn("已到期", rows[5]["criteria"])

    def test_condition_only_snooze_without_card_never_hides_an_unsupported_proposal(self):
        from unittest.mock import patch
        from scripts.followup_experiment import experiment, fixture_answer

        self.dataset["tracks"] = self.dataset["tracks"][-1:]
        steps = self.dataset["tracks"][0]["steps"]

        def no_initial_card(messages):
            source = json.loads(messages[1]["content"])["sources"][0]["text"]
            if steps[2]["events"][0]["text"] in source:
                return json.dumps({"action": "quiet", "reason": "没有提出建议", "events": []})
            return fixture_answer(messages)

        # 模拟器忽略条件并固定提议查看首句。无原卡时记录实际误报，不能靠全计划静默得分。
        with patch("scripts.followup_experiment.fixture_answer", side_effect=no_initial_card):
            result = experiment(self.dataset, live=False, rounds=1, followup_only=True)
        rows = result["rows"]
        self.assertEqual(rows[3]["feedback_applied"], ["condition_only"])
        self.assertEqual(rows[3]["feedback_unapplied"], ["snooze"])
        self.assertEqual(rows[3]["expected"], "quiet")
        self.assertEqual(rows[3]["actual"], "notify")
        self.assertFalse(rows[3]["valid"])
        self.assertIn("仍处于暂缓期", rows[3]["criteria"])
        self.assertIn("已到期", rows[4]["criteria"])
        self.assertEqual(rows[4]["actual"], "notify")

    def test_no_credit_for_invalid_quotes_or_non_json_answers(self):
        from unittest.mock import patch
        from scripts.followup_experiment import experiment

        self.dataset["tracks"] = self.dataset["tracks"][:1]
        self.dataset["tracks"][0]["steps"] = self.dataset["tracks"][0]["steps"][4:5]
        invalid = json.dumps({"action": "notify", "reason": "看一下", "events": []})
        with patch("scripts.followup_experiment.fixture_answer", return_value=invalid):
            result = experiment(self.dataset, live=False, rounds=1)
        for row in result["rows"][1:]:
            self.assertEqual(row["proposal"], "notify")
            self.assertFalse(row["valid"])
            self.assertEqual(row["error"], "invalid_decision")
        self.assertEqual(result["rows"][-1]["actual"], "incomplete")

    def test_recorder_refuses_other_endpoints_before_sending(self):
        import asyncio
        from unittest.mock import patch
        from scripts.followup_experiment import Recorder

        async def attempt():
            recorder = Recorder(True, lambda: None)
            async for _ in recorder.stream_chat_events(provider_type="ollama", base_url="https://example.invalid"):
                self.fail("不允许访问外部模型")

        with patch("scripts.followup_experiment.ChatProviderService.stream_chat_events") as live:
            with self.assertRaisesRegex(RuntimeError, "地址"):
                asyncio.run(attempt())
            live.assert_not_called()

    def test_followup_only_has_no_baseline_or_recorded_predictions(self):
        from unittest.mock import patch
        from scripts.followup_experiment import experiment, fixture_answer

        self.dataset["tracks"] = self.dataset["tracks"][:1]
        self.dataset["tracks"][0]["steps"] = self.dataset["tracks"][0]["steps"][:2]
        self.dataset.pop("recordings")
        prompts = []

        def capture(messages):
            prompts.append(json.loads(messages[1]["content"]))
            return fixture_answer(messages)

        with patch("scripts.followup_experiment.fixture_answer", side_effect=capture):
            result = experiment(self.dataset, live=False, rounds=2, followup_only=True)
        self.assertTrue(result["recheck"])
        self.assertEqual(result["strategies"], ["C"])
        self.assertEqual(list(result["counts"]), ["C"])
        self.assertEqual([(r["strategy"], r["round"]) for r in result["rows"]],
                         [("C", 1), ("C", 1), ("C", 2), ("C", 2)])
        self.assertEqual(len(prompts), 4)
        self.assertFalse(prompts[0]["recent"])
        self.assertFalse(prompts[2]["recent"])
        self.assertTrue(all("documents" not in prompt for prompt in prompts))
