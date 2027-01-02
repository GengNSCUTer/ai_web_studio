"""使用本地构造的用户轮次、模拟嵌入和内存数据库验证评测边界。"""

import asyncio
from collections import Counter
import json
from types import SimpleNamespace
import unittest

import httpx

from scripts import public_memory as m


def fixture(i):
    return dict(question_id=str(i), question_type="single-session-user", question=f"Where is my telescope{i}?",
                haystack_dates=["2023/04/10 (Mon) 17:50"], haystack_session_ids=["session"],
                answer_session_ids=["session"], answer="SECRET",
                haystack_sessions=[[dict(role="user", content=f"My telescope{i} is near the window.", has_answer=True),
                                    dict(role="assistant", content="PRIVATE"),
                                    dict(role="user", content=f"Another note {i}", has_answer=False)]])


class MemoryTest(unittest.TestCase):
    def test_sampling(self):
        manifest = json.loads(m.MANIFEST.read_text())
        self.assertEqual(Counter(r["category"] for r in manifest["rows"]), {c: (20 if c in ("multi-session", "temporal-reasoning") else 10) for c in m.CATEGORIES})
        self.assertEqual(len({r["id"] for r in manifest["rows"]}), 60)
        self.assertTrue(all(set(r) - {"cohort"} == {"id", "category", "title", "split"} for r in manifest["rows"]))
        item = fixture(1)
        self.assertTrue(m.eligible(item))
        item["haystack_sessions"][0][1]["has_answer"] = True
        self.assertFalse(m.eligible(item))
        self.assertFalse(m.eligible(dict(fixture(1), question_id="1_abs")))
        self.assertFalse(m.eligible(dict(fixture(1), question="What is my password?")))

    def test_independent_distractors_preserve_original_inputs(self):
        cases = [fixture(i) for i in range(60)]
        original = list(m.histories(cases[:40]))
        all_rows = list(m.histories(cases))
        self.assertEqual(original, all_rows[:40])
        self.assertEqual(list(m.histories(cases[40:])), all_rows[40:])

    def test_no_leakage(self):
        cases = [fixture(i) for i in range(11)]
        history = list(m.histories(cases))
        self.assertEqual(len(history[0]), 22)
        self.assertEqual(len({v[3] for v in history[0]}), 22)
        self.assertFalse(any("SECRET" in t or "PRIVATE" in t for t in m.embedding_inputs(cases)))
        cases[0]["question"] = "different"
        cases[0]["haystack_sessions"][0][0]["has_answer"] = False
        self.assertEqual(history, list(m.histories(cases)))

    def test_only_fully_injected_evidence(self):
        case = fixture(0)
        history = [("0-0", None, "complete record", "title")]
        result = SimpleNamespace(context_text="title: complete", records=[dict(id="u-0", line="title: complete")],
                                 diagnostics={"mode": "lexical"})
        self.assertEqual(m.score(case, "u", history, result)["hits"], 0)
        result.context_text = result.records[0]["line"] = "title: complete record"
        self.assertEqual(m.score(case, "u", history, result)["hits"], 1)
        result.records = []
        self.assertEqual(m.score(case, "u", history, result)["hits"], 0)
        case["haystack_sessions"][0][0]["has_answer"] = False
        with self.assertRaises(ValueError):
            m.score(case, "u", history, result)

    def test_transport_and_retrieval(self):
        cases = [fixture(i) for i in range(11)]
        texts = m.embedding_inputs(cases)
        sent = []

        def mock(request):
            self.assertEqual(str(request.url), "https://api.siliconflow.cn/v1/embeddings")
            batch = json.loads(request.content)["input"]
            self.assertLessEqual(len(batch), 8)
            sent.extend(batch)
            return httpx.Response(200, json={"data": [dict(index=i, embedding=[1.] * 1024)
                                                       for i in reversed(range(len(batch)))]})

        vectors = asyncio.run(m.precompute(texts, "mock", httpx.MockTransport(mock)))
        self.assertEqual(sent, texts)
        report = asyncio.run(m.evaluate(cases, vectors))
        self.assertEqual(report["summary"]["modes"], {"hybrid": 11})
        self.assertTrue(all(r["embedding_cache_hits"] == 22 for r in report["rows"]))
        self.assertNotIn("telescope", json.dumps(report))
        with self.assertRaises(ValueError):
            asyncio.run(m.precompute(["test", "test"], "mock", httpx.MockTransport(mock)))

        with self.assertRaises(ValueError):
            asyncio.run(m.precompute(["text"], "mock", httpx.MockTransport(mock), approved={"different"}))
        self.assertEqual(sent, texts)

    def test_failure_stops_without_retry(self):
        calls = []

        def denied(request):
            calls.append(1)
            return httpx.Response(429)

        with self.assertRaises(httpx.HTTPStatusError):
            asyncio.run(m.precompute([str(i) for i in range(10)], "mock", httpx.MockTransport(denied)))
        self.assertEqual(calls, [1])
