"""离线核对提炼评测的固定语料、发送边界、弃答和错误计量。"""

import json
import unittest
from unittest.mock import patch

import httpx

from app.services.followup_suggestion import _PROMPT
from scripts.evaluate_followup import DATASET
from scripts.evaluate_followup_deepseek import OfficialFlash, cost_range
from scripts.evaluate_followup_scope import cases, evaluate


class ScopeEvalTests(unittest.TestCase):
    def test_simulation_uses_no_transport_and_every_pair_has_review_criteria(self):
        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError):
            report = evaluate()
        self.assertEqual(report["requests"], 0)
        self.assertIsNone(report["estimated_cny"])
        path = DATASET.with_name("personal_followup_scope_v1.json")
        scope = json.loads(path.read_text(encoding="utf-8"))
        earlier = json.loads(path.with_name("personal_followup_suggestions_v1.json").read_text(encoding="utf-8"))
        reviews = dict(scope["profile_reviews"])
        for case in earlier["cases"] + scope["cases"]:
            self.assertIn(case["expect"], ("suggest", "abstain"))
            reviews[case["id"]] = case["review"]
        self.assertEqual(len(reviews), len(report["rows"]))
        for (key, criteria), row in zip(cases(), report["rows"], strict=True):
            self.assertTrue(reviews[key])
            self.assertEqual(len(criteria), 2)
            self.assertEqual((row["case"], row["status"], row["quotes"]), (key, "suggested", criteria))

    def test_official_mock_only_sends_criteria_and_counts_invalid_replies(self):
        self.verify_requests(multi=False)

    def test_multi_missing_quote_and_null_with_quotes_are_not_abstentions(self):
        items = list(cases(multi=True))
        self.assertEqual([len(criteria) for _, criteria in items], list(range(3, 9)))
        self.assertTrue(set(k for k, _ in items).isdisjoint(k for k, _ in cases()))
        path = DATASET.with_name("personal_followup_scope_multi_v1.json")
        for case in json.loads(path.read_text(encoding="utf-8"))["cases"]:
            self.assertIn(case["expect"], ("suggest", "abstain"))
            self.assertTrue(case["review"])
        self.verify_requests(multi=True)

    def verify_requests(self, *, multi):
        selected = list(cases(multi=multi))
        sent = []

        async def handle(_, request):
            body = json.loads(request.content)
            system, user = body["messages"]
            self.assertEqual(system, {"role": "system", "content": _PROMPT})
            self.assertEqual(user["role"], "user")
            criteria = json.loads(user["content"])
            self.assertEqual(criteria, selected[len(sent)][1])
            sent.append(criteria)
            answer = dict(condition=None, quotes=[])
            if len(criteria) == 3:
                answer = dict(condition=None, quotes=criteria)
            elif len(criteria) == 5:
                # 四个短引各自逐字匹配，却缺少第五条。仍须按失败计量，不能当作弃答。
                answer = dict(condition=criteria[0], quotes=criteria[:-1])
            elif not multi and len(sent) == 1:
                answer = dict(condition=criteria[0], quotes=["原文没有这句"] * 2)
            message = dict(role="assistant", content=json.dumps(answer))
            return httpx.Response(200, json=dict(id="mock", model="deepseek-flash", object="chat.completion",
                created=1, choices=[dict(index=0, message=message, finish_reason="stop")],
                usage=dict(prompt_tokens=20, completion_tokens=8, total_tokens=28, prompt_cache_hit_tokens=5)))

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle):
            report = evaluate(OfficialFlash("fake", limit=len(selected)), multi=multi)
        self.assertEqual((len(sent), report["requests"]), (len(selected), len(selected)))
        invalid = {0, 2} if multi else {0}
        for index, row in enumerate(report["rows"]):
            self.assertEqual(row["status"], "ValueError" if index in invalid else "abstained")
        self.assertTrue(all(row["condition"] is None and row["quotes"] == [] for row in report["rows"]))
        usage = dict(input_tokens=20, output_tokens=8, cached_input_tokens=5)
        self.assertEqual(report["estimated_cny"], cost_range([usage] * len(selected)))
