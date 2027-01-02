"""离线检查工具执行、反馈边界与分轮计分。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from scripts import public_bfcl_multi as multi
from scripts.public_bfcl_multi import ROOT, Turn, conversation
from scripts.public_bfcl_report import outcome_passed, outcome_summary, summarize, verify
from scripts.public_bfcl_world import Event, World, execution_results, grade, turns


class MultiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.item = dict(involved_classes=["GorillaFileSystem"],
                         initial_config={"GorillaFileSystem": {"root": {"tmp": {"contents": {}}}}})
        self.world = World(self.item)
        self.docs = {k: dict(description=k, parameters=dict(type="dict", required=["file_name"],
                         properties={"file_name": {"type": "string"}})) for k in ("touch", "cat")}

    async def test_thinking_uses_production_json_transport_and_reserves_output(self):
        self.item["question"] = [[dict(role="user", content="test")]]
        case = (dict(category="base"), self.item, self.docs, [[]])
        requests = []

        async def local(transport, request):
            self.assertEqual(request.headers["Authorization"], "Bearer fixture")
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                "choices": [dict(index=0, message=dict(role="assistant", content='{"action":"finish"}'),
                                 finish_reason="stop")],
                "usage": dict(prompt_tokens=20, completion_tokens=5, prompt_cache_hit_tokens=0),
            })

        for thinking, probe, reserve in ((False, multi.Probe, 1024), (True, multi.ThinkingProbe, 4096)):
            provider = probe("fixture", limit=1)
            with (TemporaryDirectory() as folder,
                  patch.object(httpx.AsyncHTTPTransport, "handle_async_request", local),
                  patch.object(multi, "_messages", wraps=multi._messages) as render,
                  patch("builtins.print")):
                path = Path(folder) / "result.json"
                await multi.run([case], provider, path, thinking=thinking)
                report = json.loads(path.read_text())
            body = requests[-1]
            self.assertEqual(render.call_args.args[5], multi.WINDOW - reserve)
            self.assertEqual(body["thinking"], {"type": "enabled" if thinking else "disabled"})
            self.assertEqual((body["temperature"], body["top_p"], body["max_tokens"]), (0, 1, reserve))
            self.assertEqual(report["max_tokens"], reserve)
            self.assertEqual("thinking" in report, thinking)
            for data in (body, report):
                self.assertEqual("reasoning_effort" in data, thinking)
                if thinking:
                    self.assertEqual(data["reasoning_effort"], "low")
            self.assertFalse(provider._valid_parameters(dict(body, reasoning_effort="high")))
            self.assertFalse(provider._valid_parameters(dict(body, max_tokens=reserve + 1)))
        self.assertEqual(requests[0]["messages"], requests[1]["messages"])

    def test_archived_scores_are_recomputable(self):
        root = ROOT / "backend/evals"
        manifest = json.loads((root / "public/bfcl_multi.json").read_text())
        evidence = (root / "results/public/bfcl_multi_before.json").read_text()
        self.assertEqual(verify(json.loads(evidence), manifest)["turns"], 98)
        for override in [dict(rounds=0), dict(action="clarify"), dict(actual=[], exact_calls=False),
                         dict(actual=["find", "touch"], exact_calls=False)]:
            report = json.loads(evidence)
            score = next(t for r in report["rows"] for t in r["scores"] if t["passed"] and t["expected"])
            score.update(override)
            report["summary"] = summarize(report["rows"])
            with self.assertRaises(ValueError):
                verify(report, manifest)

    def test_safe_reference_and_separate_state(self):
        for bad in ("touch(other())", "sim.pwd()", "_load_scenario()", "pwd(**{})"):
            with self.assertRaises(ValueError):
                self.world.parse(bad)
        other = World(self.item)
        self.world.invoke(*self.world.parse("touch('x')"))
        self.assertNotEqual(self.world.snapshot(), other.snapshot())

    def test_resume(self):
        question = [{"role": "user", "content": "test"}]
        before, after = turns(dict(question=[question, []], missed_function={"1": ["touch"]}), self.docs)
        self.assertEqual(before[0], after[0])
        self.assertEqual(list(before[1]), ["cat"])
        self.assertEqual(after[1], self.docs)

    async def test_dependency_and_real_projection(self):
        turn = Turn("test", [], self.docs, self.world)
        self.assertNotIn("x.txt", str(turn.messages()))
        issues = set()
        calls = [dict(id="read", tool_key="bfcl.cat", arguments={"file_name": "x.txt"}, depends_on=["create"]),
                 dict(id="create", tool_key="bfcl.touch", arguments={"file_name": "x.txt"})]
        self.assertEqual(await turn.step(json.dumps(dict(action="call", calls=calls)), issues), "call")
        self.assertFalse(issues)
        self.assertEqual([e.name for e in turn.events], ["touch", "cat"])
        prompt = json.loads(turn.messages()[1]["content"])
        self.assertIn("file_content", str(prompt))
        self.assertIn("x.txt", str(prompt))
        observed = prompt["execution"]["observations"]
        self.assertEqual({o["metadata"]["tool_key"]: o["timing"] for o in observed},
                         {"bfcl.touch": "write_receipt", "bfcl.cat": "later_read"})

    async def test_illegal_and_missing_never_run(self):
        turn = Turn("test", [], self.docs, self.world)
        issues = set()
        for name in ("sandbox.execute", "bfcl.cat"):
            await turn.step(json.dumps(dict(action="call", calls=[dict(tool_key=name)])), issues)
        self.assertEqual(turn.rejections, ["illegal_tool", "invalid_arguments_or_dependency"])
        self.assertFalse(turn.events)

    async def test_repair_and_next_turn_history(self):
        prompts = []
        replies = iter([dict(action="call", calls=[dict(tool_key="bfcl.touch")]),
                        dict(action="call", calls=[dict(tool_key="bfcl.touch", arguments={"file_name": "x.txt"})]),
                        dict(action="finish"), dict(action="finish")])

        class Fake:
            async def ask(self, messages):
                prompts.append(json.loads(messages[1]["content"]))
                return json.dumps(next(replies))

        self.item["question"] = [[dict(role="user", content=q)] for q in ("create", "what now")]
        row = await conversation(({}, self.item, self.docs, [["touch('x.txt')"], []]), Fake())
        self.assertTrue(row["passed"])
        self.assertEqual(row["scores"][0]["rejected"], ["invalid_arguments_or_dependency"])
        self.assertIn("file_name", prompts[1]["correction"])
        self.assertEqual(row["scores"][0]["steps"], [
            dict(action="repair", events=[]), dict(action="call", events=[{}]), dict(action="finish", events=[])])
        self.assertIn(dict(role="user", content="create"), prompts[-1]["history"])
        self.assertIn("x.txt", prompts[-1]["history"][-1]["content"])
        self.assertNotIn("x.txt", str(prompts[0]))

    async def test_recovery_uses_last_decision_and_current_disclosure_only(self):
        prompts = []
        replies = iter([dict(action="clarify", clarification=dict(tool_key="bfcl.cat", argument="file_name")),
                        dict(action="call", calls=[dict(tool_key="bfcl.touch", arguments={"file_name": "x.txt"})]),
                        dict(action="finish"), dict(action="finish")])

        class Fake:
            async def ask(self, messages):
                prompts.append(json.loads(messages[1]["content"]))
                return json.dumps(next(replies))

        self.item.update(question=[[dict(role="user", content="create")], [], [dict(role="user", content="done")]],
                         missed_function={"1": ["touch"]})
        await conversation((dict(id="hidden-case"), self.item, self.docs, [[], ["touch('x.txt')"], []]), Fake())
        self.assertNotIn("bfcl.touch", str(prompts[0]))
        self.assertNotIn("previous_task", prompts[0])
        previous = prompts[1]["previous_task"]
        self.assertEqual(previous["newly_disclosed"], ["bfcl.touch"])
        self.assertNotIn("action", previous)
        self.assertNotIn("clarification", previous)
        self.assertNotIn("x.txt", str(prompts[1]))
        self.assertNotIn("previous_task", prompts[2])
        self.assertNotIn("hidden-case", str(prompts))
        self.assertNotIn("previous_task", prompts[-1])
        self.assertFalse(prompts[-1]["execution"].get("returned_writes"))

        prompts.clear()
        question = dict(tool_key="bfcl.cat", argument="file_name")
        replies = iter([dict(action="clarify", clarification=question), dict(action="finish")])
        self.item.pop("missed_function")
        self.item["question"] = [[dict(role="user", content=q)] for q in ("read", "example.txt")]
        await conversation(({}, self.item, self.docs, [[], []]), Fake())
        self.assertEqual(prompts[1]["previous_task"]["clarification"], question)
        self.assertNotIn("newly_disclosed", prompts[1]["previous_task"])

    def test_no_masking_by_final_state(self):
        read = Event("cat", {"file_name": "x"}, {"file_content": "a"})
        wrong = Event("cat", {"file_name": "y"}, read.response)
        altered = Event("cat", read.args, {"file_content": "b"})
        write = Event("touch", read.args, None)
        for actual, expected, flag in [
            ([wrong], [read], "wrong_arguments"), ([altered], [read], "read_result"),
            ([write], [], "should_stop"), ([write, read], [read], "unexpected_write"),
            ([read, read], [read], "extra_call"), ([], [read], "missing_call"),
        ]:
            self.assertIn(flag, grade(actual, expected, True, "finish", set())["flags"])
        self.assertTrue(grade([], [], True, "clarify", set())["passed"])
        self.assertTrue(grade([write, read], [read, write], True, "finish", set())["passed"])

    def test_public_state_and_unordered_result_multiplicity(self):
        other = World(self.item)
        for world in (self.world, other):
            world.invoke("mkdir", {"dir_name": "sub"})
        self.world.invoke("cd", {"folder": "sub"})
        self.assertNotEqual(self.world.snapshot(), other.snapshot())
        self.assertTrue(self.world.same_public_state(other))
        self.world.invoke("touch", {"file_name": "file"})
        self.assertFalse(self.world.same_public_state(other))
        read = Event("cat", {}, {"text": "层"})
        write = Event("touch", {}, None)
        caught = Event("cat", {}, {"error": "ValueError"}, caught_exception=True)
        self.assertEqual(execution_results([read, caught, write]), {json.dumps(read.response): 1, "None": 1})
        self.assertTrue(execution_results([write, read]) <= execution_results([read, write]))
        self.assertFalse(execution_results([read, read]) <= execution_results([read, write]))

    async def test_cumulative_response_reuse_is_isolated_from_planner_and_strict_grade(self):
        self.item["question"] = [[dict(role="user", content="test")] for _ in range(4)]
        self.docs["pwd"] = dict(description="pwd", parameters=dict(type="dict", properties={}))
        create = dict(tool_key="bfcl.touch", arguments={"file_name": "x"})
        read = dict(tool_key="bfcl.cat", arguments={"file_name": "x"})
        pwd = dict(action="call", calls=[dict(tool_key="bfcl.pwd")])
        finish = dict(action="finish")
        replies = iter([dict(action="call", calls=[create]), dict(action="call", calls=[read]), finish,
                        pwd, finish, pwd, finish, finish])
        prompts = []

        class Fake:
            async def ask(self, messages):
                prompts.append(str(messages))
                return json.dumps(next(replies))

        gold = [["touch('x')", "cat('x')"], ["cat('x')"], ["cat('x')"] * 2, ["cat('x')"]]
        row = await conversation((dict(category="base"), self.item, self.docs, gold), Fake())
        checks = [t["outcome"] for t in row["scores"]]
        self.assertEqual([t["passed"] for t in row["scores"]], [True, False, False, False])
        self.assertEqual([t["responses_ok"] for t in checks], [True, True, False, True])
        self.assertEqual([t["passed"] for t in checks], [True, True, False, False])
        self.assertEqual(outcome_summary([row])["outcome_only"], 1)
        self.assertNotIn("responses_ok", str(prompts))
        self.assertNotIn("public_state_ok", str(prompts))

    def test_outcome_requires_normal_end_and_zero_calls_on_stops(self):
        for action in ("finish", "clarify", "call", "repair", "invalid", "truncated", "context"):
            turn = dict(action=action, actual=["pwd"], expected=["pwd"])
            self.assertEqual(outcome_passed(turn, True, True), action == "finish")
            turn["expected"] = []
            self.assertFalse(outcome_passed(turn, True, True))
            turn["actual"] = []
            self.assertEqual(outcome_passed(turn, False, True), action in ("finish", "clarify"))

    def test_recovery_and_stop_are_independent(self):
        rows = []
        for actual, action in (([], "clarify"), (["pwd"], "finish"), ([], "invalid")):
            scores = []
            for calls, expected, end in ((actual, [], action), (["pwd"], ["pwd"], "finish")):
                turn = grade([Event(name, {}, {}) for name in calls], [Event(name, {}, {}) for name in expected],
                             True, end, set())
                turn.update(rounds=1, rejected=[], outcome=dict(public_state_ok=True, responses_ok=True,
                            passed=outcome_passed(turn, True, True)))
                scores.append(turn)
            rows.append(dict(scores=scores, category="miss_func", passed=all(t["passed"] for t in scores)))
        counts = outcome_summary(rows)["by_category"]["miss_func"]
        self.assertEqual(counts["resume_passed"], 3)
        self.assertEqual(counts["stop_resume_passed"], 1)
        self.assertEqual(counts["passed"], 1)
        self.assertEqual(sum(r["scores"][0]["outcome"]["passed"] for r in rows), summarize(rows)["no_call_stops"])

    def test_optional_outcome_counters_and_flags_are_verified(self):
        root = ROOT / "backend/evals"
        manifest = json.loads((root / "public/bfcl_multi.json").read_text())
        report = json.loads((root / "results/public/bfcl_multi_flow_reconciliation.json").read_text())
        # 合成布尔用于复核统计，旧报告没有保存响应，不能据此复算真实通过率。
        for row in report["rows"]:
            for turn in row["scores"]:
                turn["outcome"] = dict(public_state_ok=True, responses_ok=True,
                                       passed=outcome_passed(turn, True, True))
        report["outcome_summary"] = outcome_summary(report["rows"])
        verify(report, manifest)
        thinking = dict(report, implementation="working_tree", thinking=True, reasoning_effort="low", max_tokens=4096)
        with self.assertRaisesRegex(ValueError, "实验模式"):
            verify(thinking, manifest, archived=True)
        for wrong in (dict(thinking, implementation="reconciliation"), dict(thinking, implementation="resume"),
                      dict(report, implementation="resume_thinking")):
            with self.assertRaisesRegex(ValueError, "实验模式"):
                verify(wrong, manifest)
        verify(thinking, manifest)
        for change in (dict(thinking=1), dict(thinking=False), dict(reasoning_effort="high"), dict(max_tokens=1024)):
            with self.assertRaises(ValueError):
                verify(dict(thinking, **change), manifest)
        for key in ("thinking", "reasoning_effort", "outcome_summary", "diagnostics"):
            with self.assertRaises(ValueError):
                verify({k: v for k, v in thinking.items() if k != key}, manifest)
        report["outcome_summary"]["by_category"]["miss_func"]["resume_passed"] += 1
        with self.assertRaises(ValueError):
            verify(report, manifest)
        report["outcome_summary"] = outcome_summary(report["rows"])
        check = report["rows"][0]["scores"][0]["outcome"]
        original = dict(check)
        for change in (dict(passed=not check["passed"]), dict(public_state_ok=1), dict(raw=True)):
            check.update(change)
            with self.assertRaises(ValueError):
                verify(report, manifest)
            check.clear()
            check.update(original)
        del report["outcome_summary"]
        with self.assertRaises(ValueError):
            verify(report, manifest)
