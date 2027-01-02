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
    def test_tasks_reference_files_by_name_without_internals(self):
        for task in auto.TASKS + auto.HOLDOUT + auto.RECOVERY:
            self.assertNotIn("file_id", task.query)
            for name, _ in task.files + task.excluded:
                self.assertIn(name + ".md", task.query)
                self.assertNotIn(task.file_id(name), task.query)

    def test_six_tasks_without_network(self):
        with patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect:
            report = asyncio.run(auto.evaluate())
        connect.assert_not_called()
        self.assertEqual((report["total"], report["passed"], report["requests"]), (6, 6, 0), report)
        self.assertEqual((report["dataset"], report["dataset_version"]), ("auto", 1))
        self.assertIsNone(report["estimated_cny"])
        for row, task in zip(report["rows"], auto.TASKS, strict=True):
            self.assertEqual(row["calls"][-1]["stage"], "answer")
            self.assertEqual(set(row["stage_counts"]), {"plan", "answer"})
            self.assertNotIn(task.query, str(report))
            self.assertNotIn(task.files[0][1], json.dumps(report, ensure_ascii=False))
            self.assertTrue(row["diagnostics"]["answer"]["strict"])
            self.assertIsNone(row["tokens"])

    def test_dynamic_fault_binds_real_first_choice_and_is_a_separate_score(self):
        from copy import deepcopy
        from scripts.public_results import auto as audit
        from scripts.public_benchmarks import EVALS
        data = json.loads((EVALS / "auto.json").read_text())
        reply = auto.offline_reply

        def alternate(task, step):
            return reply(replace(task, fault="list" if task.fault == "search" else "search"), step)

        with patch.object(auto, "offline_reply", alternate):
            report = asyncio.run(auto.evaluate(dynamic=True))
        self.assertEqual(report["faults"], dict(total=2, triggered=2, untriggered=0, changed=2, recovered=2, delivered=2))
        self.assertEqual([r["fault"]["bound"] for r in report["rows"]], ["search", "list"])
        self.assertIn("动态故障诊断", audit(data, report)[0])
        for key in ("scoring_version", "fault_mode"):
            with self.assertRaises(ValueError):
                audit(data, {k: v for k, v in report.items() if k != key})
        for mutate in (
            lambda r: r["calls"][-1].update(stage="review"),
            lambda r: r["diagnostics"].update(review="passed"),
            lambda r: r["checks"].update(review=True),
            lambda r: r["diagnostics"]["answer"].update(strict=False),
            lambda r: r["checks"].update(citations=False),
            lambda r: r["fault"].update(bound="list"),
            lambda r: r["trajectory"][1].update(planned=False),
        ):
            invalid = deepcopy(report)
            mutate(invalid["rows"][0])
            with self.assertRaises(ValueError):
                audit(data, invalid)

    def test_dynamic_recovery_uses_feedback_not_immediate_next_step(self):
        probe = auto.AutoProbe(auto.RECOVERY[0], None, dynamic=True)
        probe.fault = "search"
        probe.feedback = {2}
        probe.trace = [dict(op="search", plan=1, status="injected", planned=True),
                       dict(op="list", plan=3, status="ok", planned=True, hit=True),
                       dict(op="read", plan=4, status="ok", planned=True, target=0)]
        events = [dict(type="tool_call_error", tool_key=auto.PREFIX + "search")]
        self.assertTrue(auto.recovered(probe, events))
        probe.feedback = set()
        self.assertFalse(auto.recovered(probe, events))

    def test_revoke_source_during_generation_does_not_publish_text_or_sources(self):
        from sqlalchemy.orm import Session
        from app.models.project_file import ProjectFile
        probe = auto.AutoProbe(auto.TASKS[0], None)
        seed, stream = auto.seed, auto.simulated_stream
        binds = []

        def remember(db, *args, **kwargs):
            binds.append(db.get_bind())
            return seed(db, *args, **kwargs)

        def revoke(text):
            with Session(binds[0]) as db:
                db.delete(db.get(ProjectFile, probe.task.file_id(probe.task.files[0][0])))
                db.commit()
            return stream("private-draft")

        with patch.object(auto, "seed", remember), patch.object(auto, "simulated_stream", revoke):
            job, message, events, _ = asyncio.run(auto.run(probe, False))
        self.assertTrue(all(body in probe.final for _, body in probe.task.files))
        self.assertEqual(job.error_code, "tool_state_unavailable")
        self.assertFalse(job.content or message.content or json.loads(message.external_sources or "[]"))
        self.assertNotIn("private-draft", str(events))
        self.assertFalse({"answer_delta", "reasoning_delta", "tool_sources"} & {e["type"] for e in events})

    def test_short_answer_diagnostics_do_not_change_strict_score(self):
        compare, rental, _, _, _, depot = auto.TASKS
        wrong = auto.answer_diagnostics(compare, "QS47 31 [T1][T2]")
        self.assertTrue(wrong["format_match"])
        self.assertFalse(wrong["value_match"])
        wrapper = auto.answer_diagnostics(rental, "KQ62（[T1][T2]）")
        self.assertTrue(wrapper["wrapper_only"] and wrapper["value_match"])
        self.assertFalse(wrapper["strict"])
        formatted = auto.answer_diagnostics(depot, "仓库代码：**WX39**。[T2]")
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
            job, message, events, log = result = await run(probe, live)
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

    def test_zero_margin_still_limits_json_and_only_streams_thinking(self):
        seen = []
        authorize = auto.AutoProbe._authorize

        async def inspect_request(probe, request):
            body = json.loads(request.content)
            seen.append((body["stream"], body["thinking"]["type"], body["max_tokens"]))
            await authorize(probe, request)

        with (patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect,
              patch("app.core.config.settings", replace(auto.settings, context_input_margin_percent=0)),
              patch.object(auto, "TASKS", auto.TASKS[:1]), patch.object(auto.AutoProbe, "_authorize", inspect_request)):
            report = asyncio.run(auto.evaluate(thinking=True))
        connect.assert_not_called()
        self.assertEqual((report["passed"], report["requests"]), (1, 0))
        self.assertEqual({(stream, mode) for stream, mode, _ in seen}, {(True, "enabled"), (False, "disabled")})
        self.assertTrue(all(tokens <= 2048 for stream, _, tokens in seen if not stream))

    def test_diagnostics_keep_only_local_status_and_counts(self):
        marker = "敏感内容"
        events = [dict(type="tool_agent_terminal", reason="agent_clarify"),
                  dict(type="tool_agent_plan_repair", status="repaired", reason=marker),
                  dict(type="tool_agent_plan_repair", status=marker),
                  dict(type="tool_task_completion", status=marker, agent_requirements=[dict(anchor=marker)])]
        result = auto.diagnostics(auto.TASKS[0], auto.Message(content=marker), events)
        self.assertEqual(result["terminal"], "agent_clarify")
        self.assertEqual(result["repairs"], ["repaired"])
        self.assertEqual(result["accepted_requirements"], 1)
        self.assertNotIn(marker, str(result))
        events[0]["reason"] = marker
        events[-1]["agent_requirements"] = marker
        result = auto.diagnostics(auto.TASKS[0], auto.Message(content=marker), events)
        self.assertEqual(result["terminal"], "unknown")
        self.assertIsNone(result["accepted_requirements"])
        self.assertNotIn(marker, str(result))

    def test_report_exposes_only_known_job_status_and_error_codes(self):
        job = auto.ChatRun(status="failed", error_code="prepare_or_worker_error")
        self.assertEqual(auto.job_diagnostics(job), {"job_status": "failed", "error_code": "prepare_or_worker_error"})
        job.status = job.error_code = "不应写入报告"
        self.assertEqual(set(auto.job_diagnostics(job).values()), {"unknown"})

    def test_local_calculation_is_optional_and_does_not_replace_file_evidence(self):
        task = auto.TASKS[0]
        probe = auto.AutoProbe(task, None)
        original = auto.offline_reply

        def calculate(t, step):
            reply = original(t, step)
            if step != 2:
                return reply
            body = reply.json()
            args = dict(steps=[dict(op="add", operands=[1, 2])])
            body["choices"][0]["message"]["content"] = json.dumps(
                dict(action="call", calls=[dict(tool_key="calculation.compute", arguments=args)]))
            return httpx.Response(200, json=body)

        with patch.object(auto, "offline_reply", calculate):
            result = asyncio.run(auto.run(probe, False))
        self.assertEqual(auto.score(probe, *result), [])
        self.assertTrue(probe.trace[-1]["result"])
        probe.trace = [probe.trace[-1]]
        self.assertIn("reads", auto.score(probe, *result))

    def test_locator_can_explain_delivery_but_never_counts_as_full_text_hit(self):
        trace = [dict(op="list", plan=1, status="injected", planned=True),
                 dict(op="search", plan=2, status="ok", planned=True, hit=False, name_candidate=True),
                 dict(op="read", plan=3, status="ok", target=0, planned=True)]
        row = dict(trajectory=trace, fault=dict(bound="list", error=True, feedback=[2], recovered=False),
                   failures=["recovery"], checks={"recovery": False})
        self.assertTrue(auto.evidence_path(row)["delivered_via_name"])
        self.assertFalse(auto.recovery(trace, fault="list", dynamic=True, immediate=False,
                                       error=True, feedback=[2])["recovered"])
        trace[-1]["target"] = None
        self.assertFalse(auto.evidence_path(row)["delivered_via_name"])

    def test_fault_needs_new_model_decision(self):
        probe = auto.AutoProbe(auto.TASKS[-1], None)
        events = [dict(type="tool_call_error", tool_key=auto.PREFIX + "search")]
        probe.feedback = {2}
        probe.trace = [dict(op="search", plan=1, status="injected"),
                       dict(op="list", plan=1, status="ok", planned=True, hit=True), dict(op="read", plan=2, status="ok", planned=True, target=0)]
        self.assertFalse(auto.recovered(probe, events))
        probe.trace[1]["plan"] = 2
        self.assertFalse(auto.recovered(probe, events))  # 同轮猜中
        probe.trace[-1]["plan"] = 3
        self.assertTrue(auto.recovered(probe, events))
        probe.trace[-1]["planned"] = False
        self.assertFalse(auto.recovered(probe, events))
        probe.trace[-1]["planned"] = True
        probe.trace[1]["hit"] = False
        self.assertFalse(auto.recovered(probe, events))
        probe.trace[1]["hit"] = True
        probe.trace.insert(1, dict(op="read", plan=1, status="ok", planned=True, target=0))
        self.assertFalse(auto.recovered(probe, events))
        probe.trace.pop(1)
        self.assertFalse(auto.recovered(probe, []))

    def test_wrong_number_despite_valid_sources(self):
        probe = auto.AutoProbe(auto.TASKS[0], None)
        stream = auto.simulated_stream
        with patch.object(auto, "simulated_stream", lambda answer: stream(answer.replace("31", "32"))):
            result = asyncio.run(auto.run(probe, False))
        self.assertFalse(json.loads(result[1].citation_audit)["support_checked"])
        self.assertEqual(auto.score(probe, *result), ["answer"])
        result[2].append(dict(type="tool_task_completion", status="partial"))
        self.assertEqual(auto.score(probe, *result), ["completion", "answer"])

    def test_holdout_is_offline_and_sanitized(self):
        with patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect:
            report = asyncio.run(auto.evaluate(suite="holdout", thinking=True))
        connect.assert_not_called()
        self.assertEqual((report["total"], report["passed"], report["requests"]), (12, 12, 0),
                         [(r["task"], r["failures"]) for r in report["rows"]])
        self.assertEqual(report["passed"], sum(not r["failures"] for r in report["rows"]))
        self.assertEqual(len({t.name for t in auto.TASKS + auto.HOLDOUT}), 18)
        for task, row in zip(auto.HOLDOUT, report["rows"], strict=True):
            self.assertTrue(row["checks"]["provider"])
            self.assertEqual(row["passed"], all(row["checks"].values()))
            self.assertTrue(row["checks"]["answer"])
            self.assertEqual(row["diagnostics"]["terminal"], "completed")
            if task.named:
                self.assertEqual(row["diagnostics"]["accepted_requirements"], len(task.files))
            self.assertGreater(row["elapsed_s"], 0)
            self.assertNotIn(task.query, str(report))
            for _, body in task.files + task.excluded:
                self.assertNotIn(body, str(report))

    def test_independent_recovery_requires_immediate_replan(self):
        tasks = auto.RECOVERY
        self.assertEqual(len({t.name for t in auto.TASKS + auto.HOLDOUT + tasks}), 24)
        self.assertEqual(sorted(t.fault for t in tasks), ["list"] * 3 + ["search"] * 3)
        with patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect:
            report = asyncio.run(auto.evaluate(suite="recovery", thinking=True))
        connect.assert_not_called()
        self.assertEqual((report["passed"], report["requests"]), (6, 0),
                         [(r["task"], r["failures"]) for r in report["rows"]])
        for task, row in zip(tasks, report["rows"], strict=True):
            self.assertTrue(task.history and task.named and task.distractors)
            self.assertEqual(len({task.file_id(n) for n, _ in task.workspace_files}), 2)
            self.assertTrue(all(row["checks"].values()))
            for value in (task.query, task.history, *(body for _, body in task.workspace_files)):
                self.assertNotIn(value, str(report))
            probe = auto.AutoProbe(task, None)
            probe.trace = row["trajectory"]
            events = [dict(type="tool_call_error", tool_key=auto.PREFIX + task.fault)]
            probe.feedback = {2, 3}
            self.assertTrue(auto.recovered(probe, events))
            probe.trace[0]["planned"] = False
            self.assertFalse(auto.recovered(probe, events))
            probe.trace[0]["planned"] = True
            probe.trace[1]["plan"] += 1
            probe.trace[2]["plan"] += 1
            self.assertFalse(auto.recovered(probe, events))

    def test_excluded_read_or_context_fails_even_with_right_answer(self):
        task = auto.HOLDOUT[0]
        probe = auto.AutoProbe(task, None)
        result = asyncio.run(auto.run(probe, False))
        self.assertEqual(auto.score(probe, *result), [])
        probe.trace.append(dict(op="read", plan=1, status="ok", excluded=True))
        self.assertEqual(auto.score(probe, *result), ["scope"])
        probe.trace.pop()
        message = result[1]
        saved = message.external_sources
        name = task.excluded[0][0]
        for extra in (dict(metadata={"file_id": task.file_id(name)}), dict(title=name + ".md")):
            source = dict(used_in_prompt=True, display_text="截断片段", **extra)
            message.external_sources = json.dumps(json.loads(saved) + [source])
            self.assertEqual(auto.score(probe, *result), ["scope"])
        message.external_sources = saved
        probe.final += task.excluded[0][1]
        self.assertEqual(auto.score(probe, *result), ["scope"])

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
            self.assertFalse(probe.local_request_limit)

    def test_extended_mode_still_validates_before_signing(self):
        from scripts.evaluation_budget import PRESETS

        probe = auto.AutoProbe(auto.TASKS[0], None, budget=PRESETS["extended"])
        probe.expected = [dict(role="system", content="x" * 21_000),
                          dict(role="user", content=json.dumps(dict(task=probe.task.query)))]
        body = dict(model=probe.model, temperature=0, top_p=.1, max_tokens=1400, stream=False,
                    response_format=dict(type="json_object"), thinking=dict(type="disabled"), messages=probe.expected)
        for _ in range(8):
            request = httpx.Request("POST", probe.endpoint + "/chat/completions", json=body)
            asyncio.run(probe._authorize(request))
            self.assertIn("Authorization", request.headers)
        self.assertEqual(len(probe.calls), 8)
        bad = httpx.Request("POST", probe.endpoint + "/chat/completions?extra=1", json=body)
        with self.assertRaises(RuntimeError):
            asyncio.run(probe._authorize(bad))
        self.assertNotIn("Authorization", bad.headers)
        self.assertIsNone(probe.refusal)

    def test_no_default_count_ceiling_and_explicit_legacy(self):
        from scripts.evaluation_budget import PRESETS

        budget = auto.EvaluationBudget()
        self.assertIsNone(budget.max_requests)
        self.assertIsNone(budget.refusal(1000, 1024))
        self.assertEqual(budget.refusal(1000, 20001), "request_size")
        self.assertEqual(PRESETS["legacy"].refusal(7, 1), "request_count")
        for invalid in (0, -1, False):
            with self.assertRaises(ValueError):
                auto.EvaluationBudget(invalid)

    def test_local_limit_blocks_only_valid_eighth_request(self):
        original = auto.run

        async def exercise(mode):
            sent = []
            started = []

            async def transport(_, request):
                sent.append(request.extensions["probe"].task.name)
                response = auto.offline_reply(auto.TASKS[0], 0)
                if mode == "missing_usage" or mode == "last_usage" and len(sent) == 7:
                    payload = response.json()
                    del payload["usage"]
                    return httpx.Response(200, json=payload)
                return response

            async def run(probe, live):
                started.append(probe.task.name)
                if probe.task != auto.TASKS[0]:
                    return await original(probe, False)
                probe.expected = [dict(role="system", content="fixture"),
                                  dict(role="user", content=json.dumps(dict(task=probe.task.query)))]
                for i in range(8):
                    try:
                        async with probe._openai_client() as client:
                            await client.chat.completions.create(
                                model=probe.model, messages=probe.expected, stream=False, max_tokens=1400,
                                temperature=0, top_p=1 if i == 7 and mode == "invalid" else .1,
                                response_format={"type": "json_object"}, extra_body={"thinking": {"type": "disabled"}})
                    except auto.LocalRequestLimit:
                        if mode == "runtime":
                            raise RuntimeError("独立运行异常")
                        raise

            with (patch.object(auto, "run", run),
                  patch.object(httpx.AsyncHTTPTransport, "handle_async_request", transport),
                  patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect):
                report = await auto.evaluate("fake-credential", budget=auto.EvaluationBudget(7))
            connect.assert_not_called()
            self.assertEqual(len(sent), 1 if mode == "missing_usage" else 7)
            self.assertEqual(report["rows"][0]["requests"], len(sent))
            if mode == "valid":
                self.assertEqual(report["rows"][0]["failures"], ["local_request_limit"])
                self.assertEqual(len(started), 6)
                self.assertEqual(report["passed"], 5)
            else:
                self.assertEqual(len(started), 1)
                self.assertTrue(all(r["failures"] == ["stopped"] for r in report["rows"][1:]))
                if mode in ("missing_usage", "last_usage"):
                    self.assertIn("usage", report["rows"][0]["failures"])
                if mode == "invalid":
                    self.assertNotIn("local_request_limit", report["rows"][0]["failures"])

        for mode in ("valid", "invalid", "missing_usage", "last_usage", "runtime"):
            with self.subTest(mode=mode):
                asyncio.run(exercise(mode))

    def test_abort_keeps_denominator_and_hides_errors(self):
        with patch.object(auto, "run", side_effect=RuntimeError("敏感信息")) as run:
            report = asyncio.run(auto.evaluate("fake-credential"))
        self.assertEqual(run.call_count, 1)
        self.assertEqual((report["total"], report["passed"]), (6, 0))
        self.assertEqual(report["rows"][-1]["failures"], ["stopped"])
        self.assertNotIn("敏感信息", str(report))
        self.assertNotIn("fake-credential", str(report))

    def test_unexpected_tool_and_missing_usage_stop_with_denominator(self):
        async def unexpected(probe, live):
            probe.failure = "unexpected_tool"
            probe.calls.append(dict(stage="plan"))
            raise RuntimeError("不得写入报告")

        with patch.object(auto, "run", unexpected):
            report = asyncio.run(auto.evaluate("fake-credential", suite="holdout"))
        self.assertEqual((report["total"], report["requests"], report["passed"]), (12, 1, 0))
        self.assertEqual(set(report["rows"][0]["failures"]), {"runtime", "usage", "unexpected_tool"})
        self.assertTrue(all(r["failures"] == ["stopped"] for r in report["rows"][1:]))
        self.assertNotIn("不得写入报告", str(report))

    def test_usage_includes_nonstreaming_calls(self):
        calls = [dict(stage=s, input_tokens=80, output_tokens=10, cached_input_tokens=40)
                 for s in ("plan", "answer", "plan")]
        report = auto.summary(calls, True)
        self.assertEqual(report["tokens"], dict(input_tokens=240, output_tokens=30, cached_input_tokens=120))
        self.assertEqual(report["estimated_cny"], auto.cost_range(calls))
        del calls[0]["input_tokens"]
        self.assertIsNone(auto.summary(calls, True)["estimated_cny"])
