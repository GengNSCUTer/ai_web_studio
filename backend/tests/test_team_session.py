"""父运行交给新 Worker 后，成员只执行尚未发出的动作。"""

import asyncio
import os
import unittest
from unittest.mock import patch

from app.models.tool_config import WorkspaceToolSetting
from app.services.agent_team.member import Member
from app.services.chat_run_service import ChatRunService, ChatLeaseLost
from app.services.chat_tool_runtime import ChatToolPersistence
from backend.tests import test_agent_team as team, test_workspace_schedules as fixtures
from backend.tests.test_auto_agent import plan_call


class MemberSession(fixtures.Fixture):
    database = team.TeamGraph.database
    start = team.TeamGraph.start
    submit = team.TeamGraph.submit
    progress = team.TeamGraph.progress
    complete_chat = team.TeamGraph.complete_chat
    invoke = team.TeamGraph.invoke

    def setUp(self):
        super().setUp()
        from collections import defaultdict
        from app.api.routes.chat_runs import router
        self.client.app.include_router(router)
        self.enterContext(patch.dict(os.environ, AIWS_TEAM_MODE="1"))
        self.body = dict(conversation_id="source", content="请独立核对工作区资料，汇总结果", client_request_id="team",
                         tool_run_mode="auto", team_mode=True)
        self.start()
        self.seen = defaultdict(list)
        self.loop = self.enterContext(asyncio.Runner())

    def exercise(self, stage, *, revoke=False):
        async def respond(name, turn, body):
            if name == "parent" and turn == 1:
                return team.team(team.delegate("a"))
            if stage == "wave" and name == "a" and turn == 1:
                return dict(action="call", calls=[
                    dict(id="first", tool_key="workspace.files.list"),
                    dict(id="second", tool_key="workspace.files.read", arguments={"file_id": "selected"},
                         depends_on=["first"])])
            if name == "a" and turn == 1 or name == "parent" and turn == 2 and not revoke:
                return plan_call("workspace.files.read", {"file_id": "selected"})
            return dict(action="finish")

        self.respond = respond
        original = Member.authorize

        async def interrupt(member, **kwargs):
            result = await original(member, **kwargs)
            target = kwargs.get("checkpoint", (None, None))[1]
            if stage == target or stage == "reply" and kwargs.get("reply") or stage == "started" and kwargs.get("call"):
                raise ChatLeaseLost()
            return result

        with patch.object(Member, "authorize", interrupt), self.assertRaises(asyncio.CancelledError):
            self.loop.run(self.invoke())
        self.assertEqual(len(self.seen["a"]), 1)
        self.assertNotIn("body-selected", str(self.progress()))
        with self.sessions() as db:
            service = ChatRunService(db)
            self.assertTrue(service.interrupt(self.runtime.claim))
            if revoke:
                db.add(WorkspaceToolSetting(project_id="p", tool_key="workspace.files.read", is_enabled=False))
                db.commit()
            self.runtime = ChatToolPersistence(self.sessions, service.claim_next("replacement"))
        self.runtime.verify()
        result = self.loop.run(self.invoke())
        row = self.progress()["team"]["tasks"][0]
        if revoke or stage == "started":
            self.assertEqual(row["reason"], "access_denied" if revoke else "interrupted")
            self.assertEqual(len(self.seen["a"]), 1)
        else:
            self.assertEqual(row["status"], "completed")
            self.assertEqual(len(self.seen["a"]), 2)
            self.assertIn("body-selected", str(self.seen["a"][1]))
            self.assertIn("body-selected", result.context_text)
        self.assertEqual(self.progress()["team_budget"]["used"]["tools"], 1 if revoke else 3 if stage == "wave" else 2)

    def test_between_waves(self):
        self.exercise("wave")

    def test_before_tool(self):
        self.exercise("execute")

    def test_unknown_outcome(self):
        self.exercise("started")

    def test_tool_receipt(self):
        self.exercise("reply")

    def test_next_round(self):
        self.exercise("reserve")

    def test_revoked_tool(self):
        self.exercise("reply", revoke=True)


@unittest.skipUnless(os.getenv("TEST_POSTGRES_URL"), "需隔离 PostgreSQL")
class MemberSessionPostgres(MemberSession):
    database = fixtures.PostgresScheduleTests.database
