"""离线检查工具执行、反馈边界与分轮计分。"""

import json
import unittest

from scripts.public_bfcl_multi import ROOT, Turn, conversation
from scripts.public_bfcl_report import summarize, verify
from scripts.public_bfcl_world import Event, World, grade, turns


class MultiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.item = dict(involved_classes=["GorillaFileSystem"],
                         initial_config={"GorillaFileSystem": {"root": {"tmp": {"contents": {}}}}})
        self.world = World(self.item)
        self.docs = {k: dict(description=k, parameters=dict(type="dict", required=["file_name"],
                         properties={"file_name": {"type": "string"}})) for k in ("touch", "cat")}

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
