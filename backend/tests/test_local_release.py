"""隔离测试发布时对真实版本、前端构建和在途工作的检查。"""

import os
import subprocess
import sys
import unittest
from unittest.mock import Mock

import httpx

from deploy.local_release import idle, runtime


class LocalReleaseTest(unittest.TestCase):
    def test_first_health_request_uses_startup_version(self):
        script = """
import json, os
from unittest.mock import patch
from app.api.routes.health import runtime_check
os.environ["AIWS_CODE_VERSION"] = "bbbbbbbbbbbb"
with patch("app.services.health_service._connect_postgres", side_effect=RuntimeError), \\
     patch("app.services.personal_health._connect_postgres", side_effect=RuntimeError):
    assert json.loads(runtime_check().body)["code_version"] == "aaaaaaaaaaaa"
"""
        subprocess.run([sys.executable, "-c", script], check=True, env={
            **os.environ, "AIWS_CODE_VERSION": "aaaaaaaaaaaa", "PYTHON_DOTENV_DISABLED": "1"})

    def test_active_work_blocks_backup(self):
        connection = Mock()
        connection.scalar.return_value = 0
        idle(connection)
        connection.scalar.side_effect = [0, 0, 1]
        with self.assertRaisesRegex(SystemExit, "sandbox_jobs"):
            idle(connection)

    def test_missing_version_or_stale_build_blocks_switch(self):
        state = dict(code_version="a" * 12, sandbox_worker="ready")

        def handler(request):
            if request.url.port == 32007:
                return httpx.Response(200, json=state)
            return httpx.Response(200, text="current")

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            self.assertEqual(runtime(client, "current"), state)
            with self.assertRaises(SystemExit):
                runtime(client, "old")
            state["sandbox_worker"] = "unavailable"
            with self.assertRaises(SystemExit):
                runtime(client, "current")
            state.update(sandbox_worker="ready", code_version="unknown")
            with self.assertRaises(SystemExit):
                runtime(client, "current")
