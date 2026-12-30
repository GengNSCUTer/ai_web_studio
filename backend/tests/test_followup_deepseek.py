"""离线验证官方评测的授权边界、多次答复、实际结算和计量，不调用外部服务。"""

import asyncio
import json
import os
import unittest
from unittest.mock import Mock, patch

import httpx

from scripts.evaluate_followup import DATASET
from scripts.evaluate_followup_deepseek import OfficialFlash, cost_range, run
from scripts.followup_experiment import OWNER, Recorder, ScheduledArm, fixture_answer, isolated_workspace
from scripts.evaluate_followup_learning import CASES


def chunk(answer):
    data = dict(id="mock", model="deepseek-flash", object="chat.completion.chunk", created=1)
    event = dict(data, choices=[dict(index=0, delta={"content": answer}, finish_reason="stop")])
    usage = dict(data, choices=[], usage=dict(prompt_tokens=65, completion_tokens=50, total_tokens=115,
                                             prompt_cache_hit_tokens=9, prompt_cache_miss_tokens=56))
    body = "".join("data: " + json.dumps(x) + "\n\n" for x in [event, usage]) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


class DeepSeekTests(unittest.TestCase):
    def test_transfer_only_exposes_current_material_and_revised_condition(self):
        requests = []

        async def handle(_, request):
            requests.append(json.loads(request.content)["messages"][1]["content"])
            return chunk(json.dumps(dict(action="quiet", reason="等待发布", events=[])))

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle):
            report = run(OfficialFlash("fake"), "transfer", 1)
        self.assertEqual((report["requests"], len(report["rows"])), (8, 8))
        self.assertEqual([r["case_id"] for r in report["rows"] if r["expected"] == "notify"],
                         ["folding:D2", "folding:D4", "sound:D2"])
        self.assertNotIn("校外公益课堂", "".join(requests[:3]))
        self.assertIn("校外公益课堂", requests[3])
        self.assertNotIn("无损正式录音", "".join(requests[:-1]))
        self.assertIn("无损正式录音", json.loads(requests[-1])["criteria"])
        self.assertNotIn("expected", "".join(requests))
        self.assertNotIn("required_citations", "".join(requests))

    def test_preferences_pairing_and_scope_use_only_confirmed_conditions(self):
        requests = []

        async def handle(_, request):
            messages = json.loads(request.content)["messages"]
            requests.append(json.loads(messages[1]["content"]))
            return chunk(fixture_answer(messages))

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle):
            report = run(OfficialFlash("fake"), "preferences", 1)
        self.assertEqual((report["rounds"], report["requests"], report["synthetic_feedback_per_round"]),
                         (1, 24, 6))
        self.assertEqual(len(requests), len(report["rows"]))
        for totals in report["counts"].values():
            self.assertEqual((totals["total"], totals["required"], totals["corrected"], totals["missed"]),
                             (12, 6, 6, 0))
        conditions = set()
        for index in range(0, len(requests), 2):
            first, second = requests[index:index + 2]
            left, right = report["rows"][index:index + 2]
            self.assertNotEqual(left["enabled"], right["enabled"])
            self.assertEqual(left["case"], right["case"])
            for payload, row in ((first, left), (second, right)):
                method = payload.pop("method", None)
                self.assertEqual(bool(method), row["enabled"])
                self.assertEqual(row["corrected"], not row["required"])
                self.assertEqual(set(payload), {"goal", "criteria", "prior_decision", "recent", "sources"})
                self.assertFalse(payload["recent"])
                if method:
                    conditions.add(method["user_condition"])
                    self.assertNotIn(method["user_condition"], str(payload))
            self.assertEqual(first, second)
        self.assertEqual(len(conditions), 3)

    def test_only_selected_corrections_reach_suggestion_and_abstentions_have_no_substitute(self):
        path = DATASET.with_name("personal_followup_preferences_v1.json")
        profiles = json.loads(path.read_text(encoding="utf-8"))["profiles"]
        probes = json.loads(path.with_name("personal_followup_suggestions_v1.json").read_text(encoding="utf-8"))
        selected = [[text for _, text in p["history"]] for p in profiles] + [p["criteria"] for p in probes["cases"]]
        extracted, checks = [], []

        async def handle(_, request):
            body = json.loads(request.content)
            messages = body["messages"]
            user = json.loads(messages[1]["content"])
            if body["stream"]:
                checks.append(user)
                return chunk(fixture_answer(messages))
            self.assertEqual(len(messages), 2)
            self.assertEqual(body["temperature"], 0)
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertEqual(user, selected[len(extracted)])
            extracted.append(user)
            result = dict(condition=user[0], quotes=user)
            if len(extracted) == 2:
                result = dict(condition=None, quotes=[])
            if len(extracted) == 3:
                result["quotes"] = ["不存在的依据"] * 2
            message = dict(role="assistant", content=json.dumps(result, ensure_ascii=False))
            return httpx.Response(200, json=dict(id="mock", model="deepseek-flash", object="chat.completion", created=1,
                choices=[dict(index=0, message=message, finish_reason="stop")],
                usage=dict(prompt_tokens=25, completion_tokens=8, total_tokens=33, prompt_cache_hit_tokens=6)))

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle):
            report = run(OfficialFlash("fake"), "suggested", 1)
        self.assertEqual(extracted, selected)
        drafts = report["suggestions"]
        self.assertEqual(len(drafts), 9)
        self.assertEqual(report["suggestion_counts"]["paired"], dict(total=3, suggested=1, abstained=1, invalid=1))
        self.assertEqual(report["followup_requests"], 16)
        self.assertEqual([d["status"] for d in drafts[:2]], ["suggested", "abstained"])
        self.assertIsNone(drafts[2]["condition"])
        self.assertEqual(len(report["rows"]), 24)
        self.assertEqual((report["requests"], report["suggestion_requests"], len(checks)), (25, 9, 16))
        self.assertEqual([v["method"]["user_condition"] for v in checks if v.get("method")], [selected[0][0]] * 4)
        self.assertTrue(all(p["condition"] not in str(checks) for p in profiles))
        skipped = [r for r in report["rows"] if r["error"] == "no_draft"]
        self.assertEqual(len(skipped), 8)
        self.assertTrue(all(r["enabled"] and not r["method_present"] and not r["requests"] for r in skipped))
        self.assertEqual(report["counts"]["with"]["missed"], 4)
        self.assertEqual(report["suggestion_cny"], cost_range(drafts))
        calls = drafts + [a for r in report["rows"] for a in r["attempts"]]
        self.assertEqual(report["estimated_cny"], cost_range(calls))

    def test_actual_worker_separates_attempts_and_counts_both(self):
        provider = OfficialFlash("fake")
        replies = [json.dumps(dict(action="notify", reason="缺少事件", events=[])),
                   json.dumps(dict(action="quiet", reason="等待发布", events=[]))]
        sent = []

        async def handle(_, request):
            self.assertEqual(request.url, "https://api.deepseek.com/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer fake")
            sent.append(json.loads(request.content))
            return chunk(replies[len(sent) - 1])

        during = Mock(return_value=[])
        with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=OWNER, AIWS_PERSONAL_FOLLOWUP="1"), \
                patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle), \
                isolated_workspace(provider) as sessions:
            arm = ScheduledArm(sessions, "C", True, provider)
            arm.start_track()
            row = arm.execute(CASES["candidate"], during)
        during.assert_called_once()
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["messages"][1], sent[1]["messages"][1])
        for body in sent:
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertEqual(body["stream_options"], {"include_usage": True})
            self.assertNotIn("缺少事件", str(body))
        self.assertEqual(arm.answers, [replies[-1]])
        self.assertEqual(arm.replies, [replies])
        self.assertEqual([a["proposal"] for a in row["attempts"]], ["notify", "quiet"])
        self.assertEqual((row["actual"], row["proposal"], row["first_proposal"]), ("quiet", "quiet", "notify"))
        self.assertEqual((row["issue"], row["repair"], row["error"]), ("format", "repaired", None))
        self.assertEqual((row["requests"], row["retries"], row["input_tokens"], row["output_tokens"]),
                         (2, 1, 130, 100))
        self.assertEqual(cost_range(provider.calls), [0.00051236, 0.00102472])
        self.assertNotIn("fake", str(row))

    def test_official_only_and_no_hidden_retries_or_redirect(self):
        provider = OfficialFlash("fake")
        requests = []

        async def redirect(_, request):
            requests.append(request)
            return httpx.Response(307, headers={"location": "https://example.invalid"})

        async def stream():
            recorder = Recorder(True, lambda: None, provider)
            async for _ in recorder.stream_chat_events(
                    provider_type="openai-compatible", base_url=provider.endpoint, api_key=provider.placeholder,
                    model_name=provider.model, temperature=0.7, top_p=1.0, max_tokens=provider.output_limit,
                    thinking_enabled=False, messages=[dict(role="system", content="JSON"), dict(role="user", content="{}")]):
                self.fail("重定向不应被当作模型答复")

        from openai import APIStatusError
        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", redirect):
            with self.assertRaises(APIStatusError):
                asyncio.run(stream())
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), provider.endpoint + "/chat/completions")
        self.assertTrue(provider.failure)

    def test_reject_other_origin_before_attaching_credentials(self):
        with self.assertRaises(ValueError):
            OfficialFlash("")
        body = dict(model="deepseek-flash", max_tokens=1024, temperature=0.7, top_p=1.0,
                    thinking={"type": "disabled"}, stream=True, stream_options={"include_usage": True})
        for url in ("https://api.deepseek.com.example.invalid/chat/completions",
                    "http://api.deepseek.com/chat/completions", "https://api.deepseek.com/other"):
            request = httpx.Request("POST", url, json=body)
            with self.assertRaises(RuntimeError):
                asyncio.run(OfficialFlash("fake")._authorize(request))
            self.assertNotIn("Authorization", request.headers)
        request = httpx.Request("POST", "https://api.deepseek.com/chat/completions", json=body)
        with self.assertRaises(RuntimeError):
            asyncio.run(OfficialFlash("fake", limit=0)._authorize(request))
        self.assertNotIn("Authorization", request.headers)

    def test_cache_unknown_is_a_range_and_no_usage_is_unpriced(self):
        self.assertEqual(cost_range([dict(input_tokens=100, output_tokens=10)]), [0.000042, 0.00028])
        self.assertIsNone(cost_range([{}]))
        self.assertEqual(cost_range([]), [0, 0])
        with self.assertRaises(ValueError):
            cost_range([dict(input_tokens=5, output_tokens=0, cached_input_tokens=6)])
