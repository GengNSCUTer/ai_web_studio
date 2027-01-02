"""模拟模型输出，对照 Auto 单人和团队路径的真实 Worker 与引用。"""

from collections import Counter
import json
import unittest

from scripts.evaluation_budget import EvaluationBudget


class TeamComparisonTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_pair_uses_only_parent_citations(self):
        """同一虚构题，真实 Worker 完成两条路径。只模拟模型决策与生成。"""
        from copy import copy
        from dataclasses import replace
        import os
        import socket
        from unittest.mock import patch

        import httpx
        from app.services.agent_team import runner
        from scripts import auto_tasks, evaluate_auto_deepseek as auto

        # 这项回归单测独立提供已知标识，专门验证成员与主控的引用边界。
        task = replace(auto.TASKS[0], named=False, query=auto.TASKS[0].query
                       .replace("《lot-a.md》", " file_id=lot-a ").replace("《lot-b.md》", " file_id=lot-b "))
        original_reply = auto.offline_reply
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

        def reply(task, step):
            if not enabled:
                return original_reply(task, step)
            response = original_reply(task, max(0, step - 1))
            if step:
                return response
            payload = response.json()
            assignment = [dict(op="delegate", id=key, member=key, goal="核对工作区资料 " + key, file_ids=[key])
                          for key, _ in task.files]
            payload["choices"][0]["message"]["content"] = json.dumps(dict(action="team", version=0, tasks=assignment))
            return httpx.Response(200, json=payload)

        with (patch.object(socket.socket, "connect", side_effect=AssertionError("禁止联网")) as network,
              patch.dict(os.environ, AIWS_PERSONAL_USER_ID=auto_tasks.OWNER, AIWS_TEAM_MODE="1"),
              patch.object(runner, "investigate", member), patch.object(auto, "TASKS", (task,)),
              patch.object(auto, "offline_reply", reply)):
            for enabled in (False, True):
                probe = auto.AutoProbe(task, None, thinking=True, budget=EvaluationBudget(16, 65536))
                with patch.object(auto_tasks, "ChatStreamRequest", lambda **kw: schema(**kw, team_mode=enabled)):
                    outcome = await auto.run(probe, False)
                self.assertEqual(auto.score(probe, *outcome), [])
                self.assertNotIn("核对工作区资料", probe.final)
                for private in ("verify_history", "team_receipt", "team_budget", "team_state"):
                    self.assertNotIn(private, probe.final)
                self.assertNotIn("review", [call["stage"] for call in probe.calls])
                self.assertEqual(len(json.loads(outcome[1].citation_audit)["cited_labels"]), 2)
                board = json.loads(outcome[0].tool_progress_json or "{}").get("team", {})
                self.assertEqual([t["status"] for t in board.get("tasks", [])], ["completed"] * (2 if enabled else 0))
                self.assertEqual(sum(r["op"] == "read" for r in probe.trace), 4 if enabled else 2)
        self.assertEqual(rounds, {"T1": 2, "T2": 2})
        network.assert_not_called()
