"""离线覆盖真实 Worker、词法检索、故障轨迹和付费请求边界。"""

import asyncio
from dataclasses import replace
import json
import socket
import unittest
from unittest.mock import patch

import httpx

from scripts import evaluate_auto_deepseek as auto


class AutoTaskTests(unittest.TestCase):
    def test_six_tasks_without_network(self):
        with patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect:
            report = asyncio.run(auto.evaluate())
        connect.assert_not_called()
        self.assertEqual((report["total"], report["passed"], report["requests"]), (6, 6, 0), report)
        self.assertIsNone(report["estimated_cny"])
        for row, task in zip(report["rows"], auto.TASKS, strict=True):
            self.assertEqual([c["stage"] for c in row["calls"]][-2:], ["answer", "review"])
            self.assertNotIn(task.query, str(report))
            self.assertNotIn(task.files[0][1], json.dumps(report, ensure_ascii=False))
            self.assertTrue(row["diagnostics"]["answer"]["strict"])
            self.assertIsNone(row["tokens"])

    def test_short_answer_diagnostics_do_not_change_strict_score(self):
        compare, rental, _, _, _, depot = auto.TASKS
        wrong = auto.answer_diagnostics(compare, "QS47 31 [T1][T2]")
        self.assertTrue(wrong["format_match"])
        self.assertFalse(wrong["value_match"])
        wrapper = auto.answer_diagnostics(rental, "KQ62（[T1][T2]）")
        self.assertTrue(wrapper["wrapper_only"] and wrapper["value_match"])
        self.assertFalse(wrapper["strict"])
        formatted = auto.answer_diagnostics(depot, "仍在营业的仓库代码：**WX39**。[T2]")
        self.assertTrue(formatted["value_match"])
        self.assertFalse(formatted["strict"] or formatted["format_match"])
        for wrong in ("不是 WX39", "不能选择：WX39", "WX39 或 FM52", "WX39 [T2] 123", "WX390"):
            self.assertFalse(auto.answer_diagnostics(depot, wrong)["value_match"])

    def test_thinking_is_stream_only_and_never_recorded(self):
        seen = []
        authorize = auto.AutoProbe._authorize
        run = auto.run
        marker = "private-fixture-thought"

        async def inspect_request(probe, request):
            body = json.loads(request.content)
            seen.append((body["stream"], body["thinking"]["type"], marker in str(body)))
            await authorize(probe, request)

        def stream(answer):
            response = original_stream(answer)
            data = response.content.replace(b'"delta": {', b'"delta": {"reasoning_content": "' + marker.encode() + b'", ')
            self.assertIn(marker.encode(), data)
            return httpx.Response(200, content=data, headers={"content-type": "text/event-stream"})

        async def inspect_output(probe, live):
            job, message, events, log, review = result = await run(probe, live)
            self.assertFalse(job.reasoning_content or message.reasoning_content)
            self.assertNotIn(marker, str(events))
            return result

        original_stream = auto.simulated_stream
        with (patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect,
              patch.object(auto.AutoProbe, "_authorize", inspect_request), patch.object(auto, "run", inspect_output),
              patch.object(auto, "simulated_stream", stream)):
            report = asyncio.run(auto.evaluate(thinking=True))
        connect.assert_not_called()
        self.assertEqual((report["passed"], report["requests"], report["thinking"]), (6, 0, True))
        self.assertEqual(set(seen), {(True, "enabled", False), (False, "disabled", False)})
        self.assertNotIn(marker, str(report))

    def test_fault_needs_new_model_decision(self):
        probe = auto.AutoProbe(auto.TASKS[-1], None)
        events = [dict(type="tool_call_error", tool_key=auto.PREFIX + "search")]
        probe.feedback = {2}
        probe.trace = [dict(op="search", plan=1, status="injected"),
                       dict(op="list", plan=1, status="ok"), dict(op="read", plan=2, status="ok", target=0)]
        self.assertFalse(auto.recovered(probe, events))
        probe.trace[1]["plan"] = 2
        self.assertTrue(auto.recovered(probe, events))
        self.assertFalse(auto.recovered(probe, []))

    def test_invalid_endpoint_changed_body_and_limit_never_authorized(self):
        task = auto.TASKS[0]
        with self.assertRaises(ValueError):
            auto.AutoProbe(replace(task, query="外部问题"), None)
        for bad in ("target", "content", "limit", "tokens", "thinking"):
            probe = auto.AutoProbe(task, None)
            probe.expected = [dict(role="system", content="fixture"),
                              dict(role="user", content=json.dumps(dict(task=task.query)))]
            url = probe.endpoint + "/chat/completions"
            body = dict(model=probe.model, temperature=0, top_p=.1, max_tokens=1400, stream=False,
                        response_format=dict(type="json_object"), thinking=dict(type="disabled"), messages=probe.expected)
            if bad == "target":
                url += "?extra=1"
            elif bad == "content":
                body["messages"] = [dict(role="system", content="污染"), probe.expected[1]]
            elif bad == "limit":
                probe.limit = 0
            elif bad == "thinking":
                body["thinking"]["type"] = "enabled"
            else:
                body["max_tokens"] = 2049
            request = httpx.Request("POST", url, json=body)
            with self.assertRaises(RuntimeError):
                asyncio.run(probe._authorize(request))
            self.assertNotIn("Authorization", request.headers)
            self.assertFalse(probe.calls)

    def test_abort_keeps_denominator_and_hides_errors(self):
        with patch.object(auto, "run", side_effect=RuntimeError("敏感信息")) as run:
            report = asyncio.run(auto.evaluate("fake-credential"))
        self.assertEqual(run.call_count, 1)
        self.assertEqual((report["total"], report["passed"]), (6, 0))
        self.assertEqual(report["rows"][-1]["failures"], ["stopped"])
        self.assertNotIn("敏感信息", str(report))
        self.assertNotIn("fake-credential", str(report))

    def test_usage_includes_nonstreaming_calls(self):
        calls = [dict(stage=s, input_tokens=80, output_tokens=10, cached_input_tokens=40)
                 for s in ("plan", "answer", "review")]
        report = auto.summary(calls, True)
        self.assertEqual(report["tokens"], dict(input_tokens=240, output_tokens=30, cached_input_tokens=120))
        self.assertEqual(report["estimated_cny"], auto.cost_range(calls))
        del calls[0]["input_tokens"]
        self.assertIsNone(auto.summary(calls, True)["estimated_cny"])
