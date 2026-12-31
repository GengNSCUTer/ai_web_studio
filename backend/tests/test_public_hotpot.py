"""公开题评测使用虚构数据回归评分，避免把公开原题写入测试。"""

from collections import Counter
import json
import unittest
from types import SimpleNamespace

from scripts.public_hotpot import MANIFEST, Trace, answer_scores, example, score


def fixture():
    titles = [f"title {i}" for i in range(10)]
    sentences = [[f'Item  "{i}" appears.'] for i in range(10)]
    row = dict(question="Which?  ", answer="nine", id="private-id", type="bridge",
               context=dict(title=titles, sentences=sentences),
               supporting_facts=dict(title=titles[:2], sent_id=[0, 0]))
    return example(row, dict(id=row["id"], kind="bridge", order=list(reversed(range(10))), fault=True))


class HotpotTests(unittest.TestCase):
    def test_manifest(self):
        rows = json.loads(MANIFEST.read_text())["rows"]
        assert len({r["id"] for r in rows}) == len(rows) == 80
        assert Counter((r["kind"], r["fault"]) for r in rows) == {
            (kind, fault): 20 for kind in ("bridge", "comparison") for fault in (True, False)}
        assert all(sorted(r["order"]) == list(range(10)) for r in rows)

    def test_example(self):
        task = fixture()
        assert task.query.endswith("Which?")
        assert all(s not in task.query for s in ("nine", "private-id", "title", "doc-"))
        assert len(task.workspace_files) == 10 and set(task.facts) == {"doc-9", "doc-8"}

    def test_answer(self):
        assert answer_scores("The 3.5 [T1][T2]", "3.5") == (True, 1.0)
        assert answer_scores("no reply", "no") == (False, 0.0)
        assert answer_scores("blue blue", "blue") == (False, 2 / 3)

    def test_recovery(self):
        trace = Trace(fixture())
        probe = SimpleNamespace(feedback={2}, planned={(2, "list")})
        events = [dict(type="tool_call_error", tool_key="workspace.files.search")]
        assert trace.recovery(probe, events) == "untriggered"
        trace.blocked = "search"
        trace.rows = [dict(plan=1, op="search", status="injected", hits=[]),
                      dict(plan=2, op="list", status="ok", hits=["doc-8"]),
                      dict(plan=3, op="read", status="ok", hits=["doc-9"])]
        trace.planned_reads.add((3, "doc-9"))
        assert trace.recovery(probe, events) == "switched"
        trace.rows[-1]["hits"] = ["doc-8"]
        assert trace.recovery(probe, events) == "switched"
        trace.planned_reads.add((3, "doc-8"))
        assert trace.recovery(probe, events) == "recovered"
        assert trace.recovery(probe, []) != "recovered"

    def test_evidence(self):
        task = fixture()
        trace = Trace(task)
        trace.rows = [dict(op="read", hits=["doc-9", "doc-8"])]
        sources = [dict(source_type="workspace_file_read", used_in_prompt=True, citation_label=f"T{i}",
                        metadata=dict(file_id=f"doc-{9-i}"), display_text=task.files[9-i][1]) for i in range(3)]
        message = SimpleNamespace(status="done", content="nine [T0][T2]", external_sources=json.dumps(sources),
                                  citation_audit=json.dumps(dict(status="passed", cited_labels=["T0", "T2"])))
        job = SimpleNamespace(status="succeeded", content=message.content)
        events = [dict(type="answer_delta", text=message.content), dict(type="done")]
        probe = SimpleNamespace(task=task, final='Item  "0" appears. Item  "1" appe')
        result = score(probe, trace, job, message, events, None, None)
        assert result["em"] and result["evidence"] == result["cited"] == 1 and not result["passed"]

    def test_summary_keeps_untouched_faults_and_failures(self):
        from scripts.public_hotpot import summary

        row = dict(delivered=True, em=True, passed=False, limit=False, direct=True, requests=2,
                   located=0, read=0, evidence=0, cited=0, f1=1.0, fault=True, recovery="untriggered")
        result = summary([row, dict(row, delivered=False, em=False, f1=0.0, error="request_size")])
        assert result["recovery"] == {"untriggered": 2}
        assert result["total"] == 2 and result["em"] == 1 and result["passed"] == 0
        assert result["mean_f1"] == 0.5 and result["errors"] == {"request_size": 1}


class FaultTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_lookup_stays_blocked(self):
        trace = Trace(fixture())
        probe = SimpleNamespace(calls=[None])
        auto = SimpleNamespace(PREFIX="workspace.files.", ToolExecutionFeedbackError=ValueError)
        executed = []

        async def adapter(runner, *, definition, call, api_key):
            executed.append(call.tool_key)
            return [], {}

        run = trace.observe(adapter, probe, auto)
        for op in ("list", "search", "list"):
            call = SimpleNamespace(tool_key=auto.PREFIX + op)
            if op == "list":
                with self.assertRaises(ValueError):
                    await run(None, definition=None, call=call, api_key=None)
            else:
                await run(None, definition=None, call=call, api_key=None)
        assert executed == ["workspace.files.search"]
        assert [r["status"] for r in trace.rows] == ["injected", "ok", "injected"]


class ProjectionTests(unittest.TestCase):
    def test_ignore_hints_and_unavailable_catalog(self):
        from scripts.public_hotpot_projection import visible

        payload = dict(task="doc-8 title 1.md", catalog=[dict(tool_key="workspace.files.read")], tools=[],
                       execution=dict(observations=[
                           dict(source_type="workspace_file_list", metadata=dict(
                               first_file_id="doc-9", first_file_name="title 0.md", raw={"file_id": "doc-8"})),
                           dict(source_type="workspace_file_read", metadata=dict(file_id="doc-8"))]))
        assert visible(payload, fixture()) == dict(ids=1, names=1, pairs=1, all_pairs=1, read_available=False)
        meta = payload["execution"]["observations"][0]["metadata"]
        meta.update(file_10_id="doc-8", file_10_name="title 1.md")
        assert visible(payload, fixture())["pairs"] == 2
        meta.update(file_10_name="title 0.md", first_file_name="title 1.md")
        assert visible(payload, fixture())["pairs"] == 0

    def test_plan_does_not_depend_on_gold(self):
        from dataclasses import replace
        from scripts.public_hotpot_projection import fixture as plan

        task = fixture()
        other = replace(task, answer="other", facts={"doc-1": ["other"]})
        for step in range(3):
            assert plan(task, step).json() == plan(other, step).json()


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_refusal_keeps_stage_and_never_sends(self):
        import socket
        from unittest.mock import patch
        from scripts.public_hotpot import evaluate, EvaluationBudget

        with patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as connect:
            small = await evaluate(fixture(), None, budget=EvaluationBudget(max_request_bytes=1))
            capped = await evaluate(fixture(), None, budget=EvaluationBudget(max_requests=1))
        connect.assert_not_called()
        assert small["error"] == small["evaluation_stop"]["reason"] == "request_size"
        assert small["evaluation_stop"]["stage"] == "plan"
        assert not small["limit"] and not small["calls"] and not small["passed"]
        assert capped["limit"] and capped["evaluation_stop"]["reason"] == "request_count"
        assert capped["simulated_requests"] == 1 and capped["requests"] == 0
        assert capped["stage_counts"] == {"plan": 1, "answer": 0, "review": 0}
        assert capped["calls"][0]["elapsed_s"] >= 0
        assert capped["tool_calls"] == len(capped["trajectory"])
        assert "Which?" not in str(capped)

    def test_selection_and_bounds(self):
        from scripts.public_hotpot import selected_indices, EvaluationBudget

        for requests, size in [(0, 1), (33, 1), (1, 0), (1, 131073), (True, 1)]:
            with self.assertRaises(ValueError):
                EvaluationBudget(requests, size)
        args = SimpleNamespace(indices=[33, 42], start=None, stop=None, stride=None)
        assert selected_indices(args) == [33, 42]
        for indices in ([], [1, 1], [-1], [80]):
            args.indices = indices
            with self.assertRaises(ValueError):
                selected_indices(args)
        args.indices, args.start = [0], 0
        with self.assertRaises(ValueError):
            selected_indices(args)


class TeamComparisonTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_pair_uses_only_parent_citations(self):
        """同一虚构题，真实 Worker 完成两条路径。只模拟模型决策、生成和审核。"""
        from copy import copy
        from dataclasses import replace
        import os
        import socket
        from unittest.mock import patch

        import httpx
        from app.services.agent_team import runner
        from scripts import auto_tasks, evaluate_auto_deepseek as auto, public_hotpot as hot

        task = replace(fixture(), fault="")
        investigate = runner.investigate
        schema = auto_tasks.ChatStreamRequest
        rounds = Counter()

        async def member(parent, state, row, public_id, refs):
            class ReadOnlyModel:
                async def complete_chat(self, **kwargs):
                    payload = json.loads(kwargs["messages"][-1]["content"])
                    self_goal = row["goal"]
                    assert payload["task"] == self_goal and "team" not in payload
                    rounds[public_id] += 1
                    if rounds[public_id] == 1:
                        return json.dumps(dict(action="call", calls=[dict(tool_key="workspace.files.read",
                            arguments={"file_id": row["file_ids"][0]})]))
                    return json.dumps(dict(action="finish"))

            service = copy(parent.service)
            service.planner = copy(service.planner)
            service.planner.chat_provider = ReadOnlyModel()
            return await investigate(replace(parent, service=service), state, row, public_id, refs)

        def reply(task, step, review):
            response = hot.offline(task, step, review)
            if step or review or not enabled:
                return response
            payload = response.json()
            assignment = [dict(op="delegate", id=key, member=key, goal="核对工作区资料 " + key, file_ids=[key])
                          for key in ("doc-9", "doc-8")]
            payload["choices"][0]["message"]["content"] = json.dumps(dict(action="team", version=0, tasks=assignment))
            return httpx.Response(200, json=payload)

        with (patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as network,
              patch.dict(os.environ, AIWS_PERSONAL_USER_ID=auto_tasks.OWNER, AIWS_TEAM_MODE="1"),
              patch.object(runner, "investigate", member), patch.object(auto, "TASKS", (task,)),
              patch.object(auto, "offline_reply", reply)):
            for enabled in (False, True):
                trace = Trace(task)
                probe = auto.AutoProbe(task, None, thinking=True, budget=hot.EvaluationBudget(16, 65536))
                with (patch.object(auto_tasks, "ChatStreamRequest", lambda **kw: schema(**kw, team_mode=enabled)),
                      patch.object(auto.ToolAdapterRunner, "run", trace.observe(auto.ToolAdapterRunner.run, probe, auto))):
                    outcome = await auto.run(probe, False)
                result = score(probe, trace, *outcome)
                self.assertTrue(result["passed"], result)
                self.assertEqual(result["cited"], 2)
                board = json.loads(outcome[0].tool_progress_json or "{}").get("team", {})
                self.assertEqual([t["status"] for t in board.get("tasks", [])], ["completed"] * (2 if enabled else 0))
                self.assertEqual(sum(r["op"] == "read" for r in trace.rows), 4 if enabled else 2)
        self.assertEqual(rounds, {"T1": 2, "T2": 2})
        network.assert_not_called()
