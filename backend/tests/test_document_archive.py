"""历史文档只读入口保留归属核验和真实下载。"""

import base64
import json
import unittest

from fastapi import HTTPException

from app.api.routes.document_tasks import download_artifact, get_task, router
from backend.tests import agent_graph_fixtures as graph_fixture
from app.models.agent_runtime import AgentRun
from app.models.project import Project
from app.models.user import User
from app.services.agent_artifact_store import AgentArtifactStore
from backend.tests import test_chat_runs as chat_unit


class DocumentArchiveTest(unittest.TestCase):
    setUp = chat_unit.ChatRunTest.setUp
    tearDown = chat_unit.ChatRunTest.tearDown

    def test_historical_export_can_be_downloaded_only_by_its_owner(self):
        with self.sessions() as db:
            project = Project(user_id="u", name="文档归档测试")
            db.add(project)
            db.flush()
            run = AgentRun(user_id="u", project_id=project.id, runtime_kind="document_workflow",
                status="succeeded", idempotency_key="doc-archive", input_json='{"file_name":"已交付.md"}')
            db.add(run)
            db.flush()
            step = graph_fixture.seed_archived_call(run, sequence=1, call_id="export", tool_key="documents.export",
                status="succeeded", arguments_json="{}", arguments_hash="archive-fixture")

            db.flush()
            content = "已交付的历史文档".encode()
            artifact = AgentArtifactStore(db).create(run=run, step=step, artifact_type="document_export",
                content_json=json.dumps({"file_name": "已交付.md", "mime_type": "text/markdown",
                    "data_base64": base64.b64encode(content).decode()}))
            db.commit()
            self.assertEqual(get_task(run.id, db, db.get(User, "u"))["artifacts"][0]["id"], artifact.id)
            self.assertEqual(download_artifact(run.id, artifact.id, db, db.get(User, "u")).body, content)
            with self.assertRaises(HTTPException) as denied:
                download_artifact(run.id, artifact.id, db, db.get(User, "v"))
            self.assertEqual(denied.exception.status_code, 404)
        self.assertTrue(all(route.methods == {"GET"} for route in router.routes))
