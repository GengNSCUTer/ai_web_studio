"""任务运行权限与本人在 Web、飞书的控制权限相互独立。"""

import unittest
from unittest.mock import patch

from app.models.personal import PersonalTask
from app.models.project import Project
from backend.tests import test_personal_tasks as fixtures


class TaskControlTest(unittest.TestCase):
    setUp = fixtures.PersonalTest.setUp
    start = fixtures.PersonalTest.start
    new = fixtures.PersonalTest.new
    tool = fixtures.PersonalTest.tool

    def test_running_model_cannot_pause_another_task(self):
        current = self.start()
        with self.session.begin() as db:
            db.add_all([Project(id=k, user_id="owner", name=k) for k in ("p", "q")])
        for index, (source, destination) in enumerate((("p", "p"), ("p", "q"), (None, None))):
            with self.subTest(source=source, destination=destination):
                target = self.client.post("/personal-tasks", json={
                    "idempotency_key": f"target-{index}", "title": "另一任务", "goal": "继续执行",
                }).json()["id"]
                with self.session.begin() as db:
                    db.get(PersonalTask, current).project_id = source
                    db.get(PersonalTask, target).project_id = destination
                response = self.tool("studio_task", "pause", str(index), task_id=target)
                self.assertEqual(response.json()["status"], "denied")
                path = f"/personal-tasks/{target}"
                self.assertEqual(self.client.get(path).json()["status"], "active")
                self.assertEqual(self.client.post(path + "/pause").json()["status"], "paused")
                self.assertEqual(self.client.post(path + "/resume").json()["status"], "active")

    def test_channel_identity_and_web_owner_checked_before_control(self):
        target = self.new()
        path = f"/personal-tasks/{target}"
        with patch.dict("os.environ", AIWS_PERSONAL_USER_ID="another"):
            self.assertEqual(self.client.post(path + "/pause").status_code, 404)
        payload = dict(session_key="agent:studio:feishu:direct:self", call_id="pause", action="pause",
                       arguments={"task_id": target}, open_id="self", message_id="request")

        def send(**fields):
            return self.client.post("/internal/assistant/tools/studio_task", json={**payload, **fields},
                                    headers={"Authorization": "Bearer temporary"})

        for changes in ({"open_id": "other"}, {"session_key": "agent:studio:feishu:direct:other"},
                        {"message_id": None}):
            self.assertEqual(send(**changes).status_code, 403)
        self.assertEqual(self.client.get(path).json()["status"], "active")
        self.assertEqual(send().json()["data"]["status"], "paused")
        self.assertEqual(self.client.post(path + "/resume").json()["status"], "active")
