"""只使用合成样本和本地模拟 HTTP，不依赖上游缓存或模型。"""

import asyncio
from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from scripts import public_bfcl as b


def fixture():
    params = {"type": "dict", "properties": {"type": {"type": "float"},
              "units": {"type": "array", "items": {"type": "integer"}}}, "required": ["type"]}
    return {"id": "secret_id", "ground_truth": "secret_answer", "category": "secret_category",
            "question": [[{"role": "user", "content": "Choose a number."}]],
            "function": [{"name": "pick", "description": "Select a number", "parameters": params}]}


class BFCLTests(unittest.TestCase):
    def setUp(self):
        self.messages, self.schemas = b.build(fixture())
        self.gold = [{"pick": {"type": [1, 2], "units": ["", [2, 3]]}}, {"pick": {"type": [1]}}]

    def grade(self, *values):
        calls = [{"tool_key": "pick", "arguments": {"type": v}} for v in values]
        return b.score(json.dumps({"action": "call", "calls": calls}), self.gold, self.schemas)

    def test_manifest(self):
        rows = json.loads(b.MANIFEST.read_text())["rows"]
        self.assertEqual(Counter(r["category"] for r in rows), {c: 16 for c in b.CATEGORIES})
        self.assertEqual(len({r["id"] for r in rows}), 80)
        self.assertTrue(all(set(r) - {"cohort"} == {"id", "category", "title", "split"} for r in rows))

    def test_prompt(self):
        self.assertNotIn("secret_", json.dumps(self.messages))
        self.assertNotIn("ground_truth", json.dumps(self.messages))
        self.assertTrue(self.schemas["pick"].is_valid({"type": 2.5, "units": [1, 2]}))

    def test_permutations_and_multiplicity(self):
        self.assertEqual(self.grade(1, 2)["result"], "pass")
        self.assertEqual(self.grade(2, 1.0)["result"], "pass")
        self.assertEqual(self.grade(1, 1)["result"], "pass")
        self.assertEqual(self.grade(2, 2)["result"], "duplicate")
        self.assertEqual(self.grade(1)["result"], "wrong_count")
        self.assertEqual(self.grade(1, 3)["result"], "wrong_arguments")
        self.assertTrue(self.grade(True, 2)["schema_invalid"])
        self.assertFalse(self.grade(True, 2)["gold_match"])

    def test_no_call_and_invalid_plan(self):
        finish = '{"action":"finish"}'
        self.assertEqual(b.score(finish, [], {})["result"], "pass")
        self.assertEqual(b.score(finish, self.gold, {})["result"], "abstain")
        self.assertEqual(b.score('{"action":"call"}', [], {})["result"], "invalid_plan")
        self.assertEqual(b.score("{}", [], {})["result"], "invalid_plan")
        self.assertEqual(b.score('{"action":"discover"}', [], {})["result"], "unresolved")
        duplicate = [{"tool_key": "pick", "id": "same"}] * 2
        plan = json.dumps({"action": "call", "calls": duplicate})
        self.assertEqual(b.score(plan, self.gold, self.schemas)["result"], "duplicate_call_id")
        raw = '{"action":"call","calls":[{"tool_key":"unknown"}]}'
        self.assertEqual(b.score(raw, self.gold, {})["result"], "wrong_tool")
        self.assertEqual(b.score(raw, [], {})["result"], "unnecessary_call")

    def test_transport(self):
        async def local(transport, request):
            self.assertNotIn("secret_", request.content.decode())
            self.assertEqual(request.headers["Authorization"], "Bearer local")
            return httpx.Response(200, json={
                "choices": [{"message": {"role": "assistant", "content": '{"action":"finish"}'},
                             "finish_reason": "stop", "index": 0}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5}})

        cases = [({"id": "case", "category": "irrelevance"}, self.messages, self.schemas, [])] * 3
        with tempfile.TemporaryDirectory() as folder, patch.object(httpx.AsyncHTTPTransport, "handle_async_request", local):
            path = Path(folder) / "result.json"
            provider = b.Probe("local", limit=1)
            with self.assertRaises(Exception):
                asyncio.run(b.run(cases, provider, path))
            report = json.loads(path.read_text())
            self.assertEqual(report["requests"], 1)
            self.assertEqual([r["result"] for r in report["rows"]], ["pass", "stopped", "not_run"])
            self.assertNotIn("Choose a number", path.read_text())
